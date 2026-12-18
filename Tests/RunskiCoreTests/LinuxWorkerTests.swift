import XCTest
@testable import RunskiCore

final class LinuxWorkerTests: XCTestCase {
    private func worker(url: String = "https://github.com/example/demo", name: String = "mac-01",
                        profile: String = "base", labels: String = "", cpus: Int = 4, lifetime: Int = 120) throws -> LinuxWorker {
        try LinuxWorker(url: url, name: name, labels: labels, cpus: cpus, memory: 8, disk: 60,
                        profile: profile, lifetime: lifetime, cache: "/tmp/fixture")
    }

    func testLinuxCapabilities() throws {
        XCTAssertEqual(try worker().arguments[2], "runski-linux,runski-linux-arm64")
        let rust = try worker(profile: "rust", labels: "pool-a,pool-a")
        XCTAssertEqual(rust.arguments[2], "runski-linux,runski-linux-arm64,runski-rust,pool-a")
        XCTAssertFalse(rust.arguments.contains("macOS"))
    }

    func testWebProfileIsSeparateFromRustCapacity() throws {
        let web = try worker(profile: "web", labels: "pool-web,pool-web")
        XCTAssertEqual(web.arguments[2], "runski-linux,runski-linux-arm64,runski-web,pool-web")
        XCTAssertEqual(web.arguments[6], "web")
        XCTAssertThrowsError(try worker(profile: "web", labels: "RUNSKI-RUST"))
        XCTAssertThrowsError(try worker(profile: "rust", labels: "RUNSKI-WEB"))
    }

    func testInvalidArguments() {
        for url in ["http://github.com/a/b", "https://github.com/o", "https://github.com/a/b/c",
                    "https://github.com/o/..", "https://bad.example/o/r", "https://github.com/a/b?query"] {
            XCTAssertThrowsError(try worker(url: url))
        }
        for label in ["runski-macos-arm64", "MacOS", "X64", "bad label", "tag;false", "runski-rust", "runski-web"] {
            XCTAssertThrowsError(try worker(labels: label))
        }
        XCTAssertThrowsError(try worker(name: "../another"))
        XCTAssertThrowsError(try worker(profile: "unknown"))
        XCTAssertThrowsError(try worker(cpus: 0))
        XCTAssertThrowsError(try worker(lifetime: 0))
    }
}
