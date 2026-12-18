import ArgumentParser
import CryptoKit
import Foundation
import RunskiCore

/// This key only authenticates a capacity snapshot. It is never a GitHub credential.
extension Runski {
    struct Discovery: ParsableCommand {
        static let configuration = CommandConfiguration(
            abstract: "Authenticate repository-scoped runner capacity reports.",
            subcommands: [Install.self, Sign.self, SignForecast.self])

        struct Scope: ParsableArguments {
            @Option(help: "Private GitHub.com repository (owner/name).") var repo: String

            func validate() throws {
                guard repo.range(of: #"\A[A-Za-z0-9][A-Za-z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}\z"#,
                                 options: .regularExpression) != nil,
                      ![".", ".."].contains(String(repo.split(separator: "/").last ?? "")) else {
                    throw ValidationError("Expected an owner/repository.")
                }
            }

            var home: URL {
                FileManager.default.homeDirectoryForCurrentUser
                    .appendingPathComponent(".runski-discovery", isDirectory: true)
            }

            var keyFile: URL {
                let digest = SHA256.hash(data: Data(repo.lowercased().utf8))
                return home.appendingPathComponent(digest.map { String(format: "%02x", $0) }.joined() + ".sealed")
            }

            func key() throws -> Data {
                let vault = try Vault(hardwareIn: home)
                let data = try vault.open(Data(contentsOf: keyFile))
                guard data.count == 32 else { throw ValidationError("Invalid discovery key.") }
                return data
            }

            func tag(_ payload: String) throws -> String {
                let signingKey = SymmetricKey(data: try key())
                let tag = HMAC<SHA256>.authenticationCode(for: Data(payload.utf8), using: signingKey)
                return tag.map { String(format: "%02x", $0) }.joined()
            }
        }

        struct Install: ParsableCommand {
            static let configuration = CommandConfiguration(
                abstract: "Provision a new RUNSKI_DISCOVERY_KEY via an authenticated gh CLI on the coordinator.")
            @OptionGroup var scope: Scope
            @Flag(help: "Replace an existing GitHub discovery secret with this coordinator's sealed key during migration.")
            var replaceExisting = false

            private func gh(_ args: [String], input: Data? = nil) throws -> Data {
                let p = Process()
                p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
                p.arguments = ["gh"] + args
                let sink = Pipe()
                let source = Pipe()
                p.standardOutput = sink
                p.standardError = FileHandle.nullDevice
                p.standardInput = input == nil ? FileHandle.nullDevice : source.fileHandleForReading
                try p.run()
                if let input {
                    try source.fileHandleForWriting.write(contentsOf: input)
                    try source.fileHandleForWriting.close()
                }
                let data = sink.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                guard p.terminationStatus == 0 else {
                    throw ValidationError("GitHub request failed. Check repository and secret access.")
                }
                return data
            }

            func run() throws {
                let repo = scope.repo
                let info = try gh(["api", "--hostname", "github.com", "repos/\(repo)"])
                guard let metadata = try JSONSerialization.jsonObject(with: info) as? [String: Any],
                      metadata["private"] as? Bool == true, metadata["archived"] as? Bool == false,
                      metadata["full_name"] as? String == repo else {
                    throw ValidationError("Use the canonical name of a private, active repository.")
                }
                let names = try gh(["api", "--hostname", "github.com",
                                    "repos/\(repo)/actions/secrets?per_page=100", "--paginate", "--jq", ".secrets[].name"])
                let exists = String(decoding: names, as: UTF8.self).split(separator: "\n").contains("RUNSKI_DISCOVERY_KEY")
                if exists && !replaceExisting {
                    throw ValidationError("RUNSKI_DISCOVERY_KEY already exists. Refusing to replace it.")
                }
                if replaceExisting && !exists {
                    throw ValidationError("RUNSKI_DISCOVERY_KEY does not exist. Omit --replace-existing for first installation.")
                }
                // Never replace a missing hardware key while any sealed keys depend on it.
                let existing = try Vault.storedBackend(in: scope.home)
                if existing == nil, FileManager.default.fileExists(atPath: scope.home.path) {
                    guard try FileManager.default.contentsOfDirectory(atPath: scope.home.path).isEmpty else {
                        throw Vault.Error.missingKey
                    }
                }
                let vault = try Vault(hardwareIn: scope.home, createIfMissing: true)
                if !FileManager.default.fileExists(atPath: scope.keyFile.path) {
                    let key = SymmetricKey(size: .bits256)
                    let wrapped = try vault.seal(key.withUnsafeBytes { Data($0) })
                    try wrapped.write(to: scope.keyFile, options: .withoutOverwriting)
                    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: scope.keyFile.path)
                }
                let key = try scope.key()
                let encoded = key.map { String(format: "%02x", $0) }.joined()
                _ = try gh(["secret", "set", "RUNSKI_DISCOVERY_KEY", "--repo", "github.com/\(repo)"],
                           input: Data(encoded.utf8))
                print("Installed RUNSKI_DISCOVERY_KEY for \(repo).")
            }
        }

        struct Sign: ParsableCommand {
            static let configuration = CommandConfiguration(
                abstract: "Emit only the authentication tag for a fresh capacity report.")
            @OptionGroup var scope: Scope
            @Option var timestamp: Int
            @Option var linux: Int
            @Option var macos: Int

            func run() throws {
                let now = Int(Date().timeIntervalSince1970)
                guard (0...10000).contains(linux), (0...10000).contains(macos),
                      (now-90...now+15).contains(timestamp) else {
                    throw ValidationError("Invalid or stale worker counts.")
                }
                let payload = ["runski-capacity-v1", scope.repo, String(timestamp),
                               String(linux), String(macos)].joined(separator: "\n")
                print(try scope.tag(payload))
            }
        }

        struct SignForecast: ParsableCommand {
            static let configuration = CommandConfiguration(
                commandName: "sign-forecast",
                abstract: "Emit only the authentication tag for a fresh worker availability forecast.")
            @OptionGroup var scope: Scope
            @Option var timestamp: Int
            @Option(help: "Lowercase SHA-256 hex digest of the canonical pools JSON.")
            var digest: String

            func run() throws {
                let now = Int(Date().timeIntervalSince1970)
                guard (now-90...now+15).contains(timestamp) else {
                    throw ValidationError("Invalid or stale forecast timestamp.")
                }
                guard digest.range(of: #"\A[0-9a-f]{64}\z"#, options: .regularExpression) != nil else {
                    throw ValidationError("Expected a lowercase SHA-256 hex digest.")
                }
                let payload = ["runski-forecast-v1", scope.repo, String(timestamp), digest].joined(separator: "\n")
                print(try scope.tag(payload))
            }
        }
    }
}
