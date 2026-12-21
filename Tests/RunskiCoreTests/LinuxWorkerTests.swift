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

    func testTranslationIsAnOperatorOptInAndTheGuestStillAdvertisesARM64() throws {
        XCTAssertFalse(try worker().rosetta)
        let guest = try LinuxWorker(url: "https://github.com/example/app", name: "build-1",
                                    labels: "images", cpus: 4, memory: 8, disk: 40, profile: "base",
                                    lifetime: 90, cache: "/tmp/fixture", rosetta: true)
        XCTAssertTrue(guest.rosetta)
        XCTAssertEqual(guest.arguments[2], "runski-linux,runski-linux-arm64,runski-rosetta,images")
        XCTAssertThrowsError(try worker(labels: "RUNSKI-ROSETTA"))
    }

    func testPreparedAndCacheDisksAreOperatorOptIns() throws {
        func worker(_ name: String = "pool-1." + String(repeating: "a", count: 20), prepared: Bool = true,
                    warm: Int = 0) throws -> LinuxWorker {
            try LinuxWorker(url: "https://github.com/example/app", name: name, labels: "", cpus: 4, memory: 8,
                            disk: 40, profile: "base", lifetime: 90, cache: "/tmp/fixture",
                            prepared: prepared, warmDisk: warm)
        }
        func mode(_ worker: LinuxWorker, prepareOnly: Bool = false) -> [String] {
            worker.environment(prepareOnly: prepareOnly).filter { $0.hasPrefix("RUNSKI_") }
        }
        XCTAssertEqual(mode(try worker(prepared: false)),
                       ["RUNSKI_ROSETTA=0", "RUNSKI_MODE=worker", "RUNSKI_WARM_DISK=0"])
        XCTAssertEqual(mode(try worker(warm: 60)),
                       ["RUNSKI_ROSETTA=0", "RUNSKI_MODE=reuse", "RUNSKI_WARM_DISK=60"])
        XCTAssertEqual(mode(try worker(), prepareOnly: true)[1], "RUNSKI_MODE=prepare")
        XCTAssertThrowsError(try worker(prepared: false, warm: 60))
        XCTAssertThrowsError(try worker("mac-01", warm: 60))
        for size in [-1, 1, 19, 2049] { XCTAssertThrowsError(try worker(warm: size)) }
    }

    func testWebProfileIsSeparateFromRustCapacity() throws {
        let web = try worker(profile: "web", labels: "pool-web,pool-web")
        XCTAssertEqual(web.arguments[2], "runski-linux,runski-linux-arm64,runski-web,pool-web")
        XCTAssertEqual(web.arguments[6], "web")
        XCTAssertThrowsError(try worker(profile: "web", labels: "RUNSKI-RUST"))
        XCTAssertThrowsError(try worker(profile: "rust", labels: "RUNSKI-WEB"))
    }

    func testOperatorPrewarmOnlyAppliesToExactRustPool() throws {
        let fm = FileManager.default
        let home = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let folder = home.appendingPathComponent(".local/share/runski/prewarm")
        let file = folder.appendingPathComponent("pool-1.rust-toolchain")
        let suffix = String(repeating: "a", count: 20)
        func args(_ name: String, _ profile: String = "rust") throws -> [String] {
            try LinuxWorker(url: "https://github.com/example/demo", name: name, labels: "",
                            cpus: 4, memory: 8, disk: 60, profile: profile, lifetime: 120,
                            cache: "/tmp/fixture", operatorHome: home).arguments
        }
        try fm.createDirectory(at: home, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: home) }
        let name = "pool-1." + suffix
        let original = try args(name)
        XCTAssertEqual(original.count, 9)
        try fm.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        XCTAssertEqual(try args(name), original)
        try Data("1.100.0\n".utf8).write(to: file)
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        XCTAssertEqual(try args(name), original + ["1.100.0"])
        try Data("1.95.0".utf8).write(to: file)
        XCTAssertEqual(try args(name), original + ["1.95.0"])
        for other in ["pool-1", "pool-1." + suffix.uppercased(), name + "0", "pool-2." + suffix] {
            XCTAssertEqual(try args(other).count, 9)
        }
        for invalid in ["", "stable", "1", "01.99.0", "1.100.0-rc", "1.100.0\n\n",
                        "1.2.0;true", "1.2.3\u{0}", String(repeating: "1", count: 34)] {
            try Data(invalid.utf8).write(to: file)
            XCTAssertThrowsError(try args(name))
        }
        XCTAssertEqual(try args(name, "base").count, 9)
        XCTAssertEqual(try args(name, "web").count, 9)
        try Data("1.100.0\n".utf8).write(to: file)
        try fm.setAttributes([.posixPermissions: 0o644], ofItemAtPath: file.path)
        XCTAssertThrowsError(try args(name))
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: folder.path)
        XCTAssertThrowsError(try args(name))
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: folder.path)
        let other = home.appendingPathComponent("other")
        try fm.linkItem(at: file, to: other)
        XCTAssertThrowsError(try args(name))
        try fm.removeItem(at: file)
        try fm.createSymbolicLink(at: file, withDestinationURL: other)
        XCTAssertThrowsError(try args(name))
        try fm.removeItem(at: folder)
        try fm.createSymbolicLink(at: folder, withDestinationURL: home)
        XCTAssertThrowsError(try args(name))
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
