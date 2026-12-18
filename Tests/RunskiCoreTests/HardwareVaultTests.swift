import XCTest
import CryptoKit
import Security
@testable import RunskiCore

final class HardwareVaultTests: XCTestCase {
    private let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    override func tearDown() {
        try? FileManager.default.removeItem(at: home)
        super.tearDown()
    }

    func testCheckWithoutKeyIsReadOnly() {
        XCTAssertThrowsError(try Vault(hardwareIn: home)) { error in
            guard case Vault.Error.missingKey = error else { return XCTFail("Expected missing key") }
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: home.path))
    }

    func testHardwareUnavailableCannotCreateSoftwareKey() {
        XCTAssertThrowsError(try Vault(directory: home, useEnclave: false, requireHardware: true) {
            XCTFail("Hardware should not be contacted")
            throw Vault.Error.verificationFailed
        }) { error in
            guard case Vault.Error.enclaveUnavailable = error else { return XCTFail("Expected unavailable") }
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: home.path))
    }

    func testStrictCheckAndInitRefuseExistingSoftwareKey() throws {
        let original = try Vault(directory: home, preferSecureEnclave: false)
        let sealed = try original.sealString("sentinel")
        let bytes = try Data(contentsOf: original.keyFileURL)
        XCTAssertThrowsError(try original.verifyHardware())
        for create in [false, true] {
            XCTAssertThrowsError(try Vault(hardwareIn: home, createIfMissing: create)) { error in
                guard case Vault.Error.hardwareRequired = error else { return XCTFail("Expected hardware required") }
            }
            XCTAssertEqual(try Data(contentsOf: original.keyFileURL), bytes)
            XCTAssertEqual(try Vault(directory: home).openString(sealed), "sentinel")
        }
    }

    func testDeniedCreationLeavesNoKey() {
        XCTAssertThrowsError(try Vault(directory: home, useEnclave: true, requireHardware: true) {
            throw NSError(domain: NSOSStatusErrorDomain, code: Int(errSecInteractionNotAllowed))
        }) { error in
            guard case Vault.Error.interactionNotAllowed = error else { return XCTFail("Expected denied hardware access") }
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: home.path))
    }

    func testHardwareReopen() throws {
        guard Vault.secureEnclaveAvailable else { throw XCTSkip("No Secure Enclave") }
        let first: Vault
        do { first = try Vault(hardwareIn: home, createIfMissing: true) }
        catch Vault.Error.interactionNotAllowed {
            XCTAssertFalse(FileManager.default.fileExists(atPath: home.path))
            throw XCTSkip("Secure Enclave unavailable in this session")
        }
        try first.verifyHardware()
        let original = try Data(contentsOf: first.keyFileURL)
        let nonce = UUID().uuidString
        let sealed = try first.sealString(nonce)
        let second = try Vault(hardwareIn: home)
        XCTAssertEqual(try second.openString(sealed), nonce)
        try second.verifyHardware()
        XCTAssertEqual(try Data(contentsOf: first.keyFileURL), original)
    }
}
