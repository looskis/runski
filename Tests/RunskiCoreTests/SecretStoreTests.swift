import XCTest
@testable import RunskiCore

final class SecretStoreTests: XCTestCase {
    func testUnreadableStoreCannotBeReplaced() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        let vault = try Vault(directory: dir, preferSecureEnclave: false)
        let store = SecretStore(vault: vault, directory: dir)
        let file = dir.appendingPathComponent("secrets.json")
        XCTAssertEqual(try SecretStore.validatedNames(in: dir), [])
        XCTAssertTrue(try store.all().isEmpty)
        try store.set("FIRST", value: UUID().uuidString)
        XCTAssertEqual(try SecretStore.validatedNames(in: dir), ["FIRST"])
        var bytes = try Data(contentsOf: file)
        bytes.removeLast()
        try bytes.write(to: file)
        XCTAssertThrowsError(try SecretStore.validatedNames(in: dir))
        XCTAssertThrowsError(try store.all())
        XCTAssertThrowsError(try store.set("SECOND", value: UUID().uuidString))
        XCTAssertThrowsError(try store.remove("FIRST"))
        XCTAssertEqual(try Data(contentsOf: file), bytes)
    }

    func testBrokenLinkIsNotAnEmptyStore() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        let vault = try Vault(directory: dir, preferSecureEnclave: false)
        let store = SecretStore(vault: vault, directory: dir)
        let file = dir.appendingPathComponent("secrets.json")
        try FileManager.default.createSymbolicLink(atPath: file.path, withDestinationPath: "unavailable")
        XCTAssertThrowsError(try store.all())
        XCTAssertThrowsError(try store.set("KEY", value: UUID().uuidString))
        XCTAssertThrowsError(try store.remove("KEY"))
        XCTAssertEqual(try FileManager.default.destinationOfSymbolicLink(atPath: file.path), "unavailable")
    }
}
