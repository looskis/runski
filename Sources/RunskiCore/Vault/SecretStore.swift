import Foundation

/// Local, device-bound secrets exposed to jobs as environment variables.
///
/// Unlike GitHub repository secrets, these never leave the Mac: they are sealed
/// by ``Vault`` and injected into each step's environment at run time, so a
/// workflow can use `$SIGNING_PASSWORD` without the value ever being uploaded.
public final class SecretStore: @unchecked Sendable {
    private struct File: Codable {
        var secrets: [String: Data] = [:]
    }

    private let vault: Vault
    private let fileURL: URL
    private let lock = NSLock()

    public init(vault: Vault, directory: URL) {
        self.vault = vault
        self.fileURL = directory.appendingPathComponent("secrets.json")
    }

    /// Best-effort listing for callers using the original nonthrowing API.
    public static func names(in directory: URL) -> [String] {
        (try? validatedNames(in: directory)) ?? []
    }

    public static func validatedNames(in directory: URL) throws -> [String] {
        try load(from: directory.appendingPathComponent("secrets.json")).secrets.keys.sorted()
    }

    private static func load(from fileURL: URL) throws -> File {
        let data: Data
        do { data = try Data(contentsOf: fileURL) }
        catch let error as CocoaError where error.code == .fileReadNoSuchFile {
            // A dangling symlink must not be replaced by an empty store.
            if (try? FileManager.default.destinationOfSymbolicLink(atPath: fileURL.path)) != nil { throw error }
            return File()
        }
        do { return try JSONDecoder().decode(File.self, from: data) }
        catch { throw WorkerError("Cannot decode the local secrets file.") }
    }

    private func save(_ file: File) throws {
        let data = try JSONEncoder().encode(file)
        try data.write(to: fileURL, options: [.atomic])
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: fileURL.path)
    }

    public static func validate(name: String) -> Bool {
        let pattern = "^[A-Za-z_][A-Za-z0-9_]*$"
        return name.range(of: pattern, options: .regularExpression) != nil
    }

    public func set(_ name: String, value: String) throws {
        lock.lock(); defer { lock.unlock() }
        var file = try Self.load(from: fileURL)
        file.secrets[name] = try vault.sealString(value)
        try save(file)
    }

    public func remove(_ name: String) throws {
        lock.lock(); defer { lock.unlock() }
        var file = try Self.load(from: fileURL)
        file.secrets.removeValue(forKey: name)
        try save(file)
    }

    public func names() -> [String] {
        lock.lock(); defer { lock.unlock() }
        return (try? Self.load(from: fileURL).secrets.keys.sorted()) ?? []
    }

    /// Decrypt every secret. Values are returned in memory only.
    public func all() throws -> [String: String] {
        lock.lock(); defer { lock.unlock() }
        var out: [String: String] = [:]
        for (k, blob) in try Self.load(from: fileURL).secrets {
            out[k] = try vault.openString(blob)
        }
        return out
    }
}
