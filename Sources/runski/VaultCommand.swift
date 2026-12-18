import ArgumentParser
import Foundation
import RunskiCore

extension Runski {
    struct VaultCommand: ParsableCommand {
        static let configuration = CommandConfiguration(
            commandName: "vault",
            abstract: "Provision and verify a persistent hardware vault without registering a runner.",
            subcommands: [Initialize.self, Check.self])

        struct Initialize: ParsableCommand {
            static let configuration = CommandConfiguration(
                commandName: "init", abstract: "Initialize or reopen a Secure Enclave vault and verify it in a fresh process.")
            @OptionGroup var global: GlobalOptions
            @Option(name: .long, help: "Wait up to this many seconds for macOS to allow hardware access.")
            var waitSeconds: Int = 0

            func run() throws {
                guard (0...3600).contains(waitSeconds) else {
                    throw ValidationError("--wait-seconds must be between 0 and 3600")
                }
                let home = global.paths.home.standardizedFileURL
                let deadline = ProcessInfo.processInfo.systemUptime + Double(waitSeconds)
                var waiting = false
                while true {
                    do {
                        let vault = try Vault(hardwareIn: home, createIfMissing: true)
                        try vault.verifyHardware()
                        break
                    } catch Vault.Error.interactionNotAllowed {
                        let left = deadline - ProcessInfo.processInfo.systemUptime
                        guard left > 0 else { throw Vault.Error.interactionNotAllowed }
                        if !waiting {
                            let hint = "Waiting for Secure Enclave access. Sign in and unlock macOS as the runner user.\n"
                            FileHandle.standardError.write(Data(hint.utf8))
                            waiting = true
                        }
                        Thread.sleep(forTimeInterval: min(3, left))
                    }
                }

                // Reopen through the same executable an independent invocation will use.
                // No secrets, wrapped key bytes or account passwords cross this boundary.
                guard let binary = Bundle.main.executableURL else { throw Vault.Error.verificationFailed }
                let child = Process()
                child.executableURL = binary.resolvingSymlinksInPath()
                child.arguments = ["vault", "check", "--home", home.path]
                child.standardInput = FileHandle.nullDevice
                try child.run()
                child.waitUntilExit()
                guard child.terminationReason == .exit, child.terminationStatus == 0 else {
                    throw Vault.Error.verificationFailed
                }
                print("Secure Enclave vault reopened and verified in a separate process.")
            }
        }

        struct Check: ParsableCommand {
            static let configuration = CommandConfiguration(
                abstract: "Test a saved Secure Enclave key without creating files or opening stored secrets.")
            @OptionGroup var global: GlobalOptions
            func run() throws {
                let vault = try Vault(hardwareIn: global.paths.home)
                try vault.verifyHardware()
                print("Secure Enclave vault passed a seal and open check.")
            }
        }
    }
}
