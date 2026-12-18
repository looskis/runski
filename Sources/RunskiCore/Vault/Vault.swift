import Foundation
import CryptoKit
import Security

/// Seals runner credentials and local secrets using a persistent P-256 key.
/// An existing vault always keeps its original backend. On supported Macs a
/// new hardware key must be usable in this session, including after reopening.
/// A missing login session must never pin a new vault to software.
public final class Vault: @unchecked Sendable {
    public enum Backend: String, Codable, Sendable {
        case secureEnclave
        case software
    }

    public enum Error: Swift.Error, CustomStringConvertible {
        case enclaveUnavailable
        case interactionNotAllowed
        case hardwareRequired
        case verificationFailed
        case missingKey
        case corruptKeyFile
        case corruptBlob
        case wrongVersion(UInt8)
        public var description: String {
            switch self {
            case .enclaveUnavailable:
                return "This vault requires its original Secure Enclave. No key was replaced."
            case .interactionNotAllowed:
                return "Secure Enclave access denied (-25308). Sign in to macOS as the runner user and unlock that session, then retry. No software key was substituted."
            case .hardwareRequired:
                return "This operation requires a Secure Enclave vault. Existing software vaults must be kept intact. Use a separate runner home for hardware registration."
            case .verificationFailed:
                return "Secure Enclave vault verification failed."
            case .missingKey:
                return "Vault key missing. Restore the original vault or register in a new runner home."
            case .corruptKeyFile: return "vault key file is corrupt"
            case .corruptBlob: return "sealed blob is corrupt"
            case .wrongVersion(let v): return "unsupported sealed blob version \(v)"
            }
        }
    }

    private struct KeyFile: Codable {
        var backend: Backend
        var key: Data
        var createdAt: Date
    }

    private enum Key {
        case enclave(SecureEnclave.P256.KeyAgreement.PrivateKey)
        case software(P256.KeyAgreement.PrivateKey)

        var publicKey: P256.KeyAgreement.PublicKey {
            switch self {
            case .enclave(let k): return k.publicKey
            case .software(let k): return k.publicKey
            }
        }

        func sharedSecret(with pub: P256.KeyAgreement.PublicKey) throws -> SharedSecret {
            switch self {
            case .enclave(let k): return try Vault.withEnclaveErrors { try k.sharedSecretFromKeyAgreement(with: pub) }
            case .software(let k): return try k.sharedSecretFromKeyAgreement(with: pub)
            }
        }
    }

    private static let blobVersion: UInt8 = 1
    private static let hkdfInfo = Data("runski.vault.v1".utf8)

    public let backend: Backend
    public let keyFileURL: URL
    private let key: Key

    private static func withEnclaveErrors<T>(_ operation: () throws -> T) throws -> T {
        do { return try operation() }
        catch let error as NSError where error.domain == NSOSStatusErrorDomain &&
            error.code == Int(errSecInteractionNotAllowed) {
            throw Error.interactionNotAllowed
        }
    }

    private static func readKey(_ url: URL) throws -> KeyFile? {
        let data: Data
        do { data = try Data(contentsOf: url) }
        catch let error as CocoaError where error.code == .fileReadNoSuchFile { return nil }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        do { return try decoder.decode(KeyFile.self, from: data) }
        catch { throw Error.corruptKeyFile }
    }

    // Opening the handle alone does not prove that this process can use it.
    // Check before accepting a runner registration or sealing another secret.
    private static func usableKey(_ data: Data) throws -> SecureEnclave.P256.KeyAgreement.PrivateKey {
        try withEnclaveErrors {
            let key = try SecureEnclave.P256.KeyAgreement.PrivateKey(dataRepresentation: data)
            _ = try key.sharedSecretFromKeyAgreement(with: P256.KeyAgreement.PrivateKey().publicKey)
            return key
        }
    }

    private static func entries(_ directory: URL) throws -> [String] {
        do { return try FileManager.default.contentsOfDirectory(atPath: directory.path) }
        catch let error as CocoaError where error.code == .fileReadNoSuchFile { return [] }
    }

    /// Inspect the stored mode without creating a vault or contacting the enclave.
    public static func storedBackend(in directory: URL) throws -> Backend? {
        try readKey(directory.appendingPathComponent("vault.key"))?.backend
    }

    /// Software remains available for machines without enclave support and
    /// explicit test setups. Never change the backend of an existing vault.
    public convenience init(directory: URL, preferSecureEnclave: Bool = true) throws {
        try self.init(directory: directory, useEnclave: preferSecureEnclave && SecureEnclave.isAvailable,
                      generate: { try SecureEnclave.P256.KeyAgreement.PrivateKey() })
    }

    /// Require a usable hardware key, even if the device reports no enclave.
    /// A check must never create a replacement if the key is missing.
    public convenience init(hardwareIn directory: URL, createIfMissing: Bool = false) throws {
        try self.init(directory: directory, useEnclave: SecureEnclave.isAvailable,
                      requireHardware: true, createIfMissing: createIfMissing,
                      generate: { try SecureEnclave.P256.KeyAgreement.PrivateKey() })
    }

    init(directory: URL, useEnclave: Bool, requireHardware: Bool = false, createIfMissing: Bool = true,
         generate: () throws -> SecureEnclave.P256.KeyAgreement.PrivateKey) throws {
        let fm = FileManager.default
        let url = directory.appendingPathComponent("vault.key")
        keyFileURL = url
        if let file = try Self.readKey(url) {
            switch file.backend {
            case .secureEnclave:
                guard SecureEnclave.isAvailable else { throw Error.enclaveUnavailable }
                key = .enclave(try Self.usableKey(file.key))
            case .software:
                guard !requireHardware else { throw Error.hardwareRequired }
                key = .software(try P256.KeyAgreement.PrivateKey(rawRepresentation: file.key))
            }
            backend = file.backend
            return
        }

        guard createIfMissing else { throw Error.missingKey }
        guard !requireHardware || useEnclave else { throw Error.enclaveUnavailable }

        // Never strand existing ciphertext by making a replacement key.
        let paths = Paths(home: directory)
        let files = try Self.entries(directory)
        if files.contains("secrets.json") || files.contains("vault.key") { throw Error.missingKey }
        if files.contains("runners"), try !Self.entries(paths.runnersDir).isEmpty { throw Error.missingKey }
        let file: KeyFile
        if useEnclave {
            let generated = try Self.withEnclaveErrors(generate)
            let enclave = try Self.usableKey(generated.dataRepresentation)
            key = .enclave(enclave)
            backend = .secureEnclave
            file = KeyFile(backend: backend, key: enclave.dataRepresentation, createdAt: Date())
        } else {
            let software = P256.KeyAgreement.PrivateKey()
            key = .software(software)
            backend = .software
            file = KeyFile(backend: backend, key: software.rawRepresentation, createdAt: Date())
        }
        try fm.createDirectory(at: directory, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(file)
        // Publish a fully written, private key only if another process hasn't
        // initialized the same home in the meantime.
        let temp = directory.appendingPathComponent(".vault-\(UUID().uuidString)")
        defer { try? fm.removeItem(at: temp) }
        guard fm.createFile(atPath: temp.path, contents: data, attributes: [.posixPermissions: 0o600]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try fm.linkItem(at: temp, to: url)
    }

    /// Exercise this exact wrapping key without reading any runner or job secret.
    public func verifyHardware() throws {
        guard backend == .secureEnclave else { throw Error.hardwareRequired }
        let challenge = Data(UUID().uuidString.utf8)
        let sealed = try seal(challenge)
        guard try open(sealed) == challenge else { throw Error.verificationFailed }
    }

    public static var secureEnclaveAvailable: Bool { SecureEnclave.isAvailable }

    // MARK: - Seal / open

    /// Blob layout: `version(1) | ephemeralPublicKey(65, X9.63) | nonce(12) | ciphertext | tag(16)`.
    public func seal(_ plaintext: Data) throws -> Data {
        let ephemeral = P256.KeyAgreement.PrivateKey()
        let shared = try ephemeral.sharedSecretFromKeyAgreement(with: key.publicKey)
        let ephemeralPub = ephemeral.publicKey.x963Representation
        let symmetric = shared.hkdfDerivedSymmetricKey(using: SHA256.self, salt: ephemeralPub,
                                                       sharedInfo: Vault.hkdfInfo, outputByteCount: 32)
        let sealed = try AES.GCM.seal(plaintext, using: symmetric)
        var blob = Data([Vault.blobVersion])
        blob.append(ephemeralPub)
        blob.append(sealed.nonce.withUnsafeBytes { Data($0) })
        blob.append(sealed.ciphertext)
        blob.append(sealed.tag)
        return blob
    }

    public func open(_ blob: Data) throws -> Data {
        guard blob.count >= 1 + 65 + 12 + 16 else { throw Error.corruptBlob }
        var cursor = blob.startIndex
        let version = blob[cursor]; cursor += 1
        guard version == Vault.blobVersion else { throw Error.wrongVersion(version) }
        let ephemeralPub = blob.subdata(in: cursor..<(cursor + 65)); cursor += 65
        let nonceData = blob.subdata(in: cursor..<(cursor + 12)); cursor += 12
        let tag = blob.subdata(in: (blob.endIndex - 16)..<blob.endIndex)
        let ciphertext = blob.subdata(in: cursor..<(blob.endIndex - 16))
        let pub = try P256.KeyAgreement.PublicKey(x963Representation: ephemeralPub)
        let shared = try key.sharedSecret(with: pub)
        let symmetric = shared.hkdfDerivedSymmetricKey(using: SHA256.self, salt: ephemeralPub,
                                                       sharedInfo: Vault.hkdfInfo, outputByteCount: 32)
        let box = try AES.GCM.SealedBox(nonce: AES.GCM.Nonce(data: nonceData), ciphertext: ciphertext, tag: tag)
        return try AES.GCM.open(box, using: symmetric)
    }

    public func sealString(_ s: String) throws -> Data { try seal(Data(s.utf8)) }
    public func openString(_ blob: Data) throws -> String {
        String(decoding: try open(blob), as: UTF8.self)
    }

    public func seal<T: Encodable>(json value: T) throws -> Data {
        try seal(JSONEncoder().encode(value))
    }
    public func open<T: Decodable>(json blob: Data, as type: T.Type = T.self) throws -> T {
        try JSONDecoder().decode(T.self, from: try open(blob))
    }
}
