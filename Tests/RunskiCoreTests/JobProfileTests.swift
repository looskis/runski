import XCTest
@testable import RunskiCore

extension JobRunnerTests {
    private func profiledMessage(_ steps: [ActionStep] = [], event: String = "push", ref: String = "refs/heads/main",
                                 workflow: String = ".github/workflows/ci.yml", job: String = "build") -> AgentJobRequestMessage {
        var msg = message(steps: steps)
        msg.contextData?["github"] = .dict([
            ("repository", .string("acme/app")), ("event_name", .string(event)),
            ("ref", .string(ref)), ("job", .string(job)),
            ("workflow_ref", .string("acme/app/\(workflow)@\(ref)"))
        ])
        return msg
    }

    private func installProfile(_ paths: Paths, hook: String? = nil, mode: Int = 0o600) throws {
        var rule: [String: Any] = [
            "repository": "acme/app", "ref": "refs/heads/main", "workflow": ".github/workflows/ci.yml",
            "job": "build", "cache": true, "cargoJobs": 4, "testThreads": 3,
            "incremental": false, "devDebug": 0, "testDebug": 1
        ]
        if let hook { rule["compilerHook"] = hook }
        let url = paths.home.appendingPathComponent("profile.json")
        let data = try JSONSerialization.data(withJSONObject: ["version": 1, "rules": [rule]])
        try data.write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: mode], ofItemAtPath: url.path)
    }

    func testProfileOptInScopeAndCache() throws {
        let (paths, _, _, _) = try makeEnv()
        defer { try? FileManager.default.removeItem(at: paths.home) }
        XCTAssertNil(try JobProfile.load(paths: paths, message: profiledMessage()))
        try installProfile(paths)
        for job in [profiledMessage(event: "pull_request"), profiledMessage(event: "pull_request_target"),
                    profiledMessage(event: "release"), profiledMessage(ref: "refs/tags/v1"),
                    profiledMessage(ref: "refs/heads/other"), profiledMessage(workflow: ".github/workflows/different.yml"),
                    profiledMessage(job: "deploy"), message(steps: [])] {
            XCTAssertNil(try JobProfile.load(paths: paths, message: job))
        }
        let first = try XCTUnwrap(JobProfile.load(paths: paths, message: profiledMessage()))
        XCTAssertEqual(first.defaults["CARGO_PROFILE_DEV_INCREMENTAL"], "false")
        XCTAssertEqual(first.defaults["CARGO_PROFILE_TEST_DEBUG"], "1")
        XCTAssertNil(first.defaults["CARGO_PROFILE_RELEASE_DEBUG"])
        let target = try XCTUnwrap(first.defaults["CARGO_TARGET_DIR"])
        XCTAssertTrue(target.hasPrefix(paths.home.path + "/cargo-targets/"))
        XCTAssertEqual(target, try JobProfile.load(paths: paths, message: profiledMessage())?.defaults["CARGO_TARGET_DIR"])
        let manual = try XCTUnwrap(JobProfile.load(paths: paths, message: profiledMessage(event: "workflow_dispatch")))
        XCTAssertNotEqual(target, manual.defaults["CARGO_TARGET_DIR"])
        var other = profiledMessage()
        other.contextData?["github"] = .dict([("repository", .string("other/app")), ("job", .string("build")),
                                             ("ref", .string("refs/heads/main")), ("event_name", .string("push")),
                                             ("workflow_ref", .string("acme/app/.github/workflows/ci.yml@refs/heads/main"))])
        XCTAssertNil(try JobProfile.load(paths: paths, message: other))
    }

    func testProfileFileAndHookGuards() throws {
        let (paths, _, _, _) = try makeEnv()
        defer { try? FileManager.default.removeItem(at: paths.home) }
        try installProfile(paths, mode: 0o644)
        XCTAssertThrowsError(try JobProfile.load(paths: paths, message: profiledMessage()))
        try installProfile(paths, hook: "./from-workspace")
        XCTAssertThrowsError(try JobProfile.load(paths: paths, message: profiledMessage()))
        let file = paths.home.appendingPathComponent("profile.json")
        try FileManager.default.removeItem(at: file)
        try FileManager.default.createSymbolicLink(atPath: file.path, withDestinationPath: "missing")
        XCTAssertThrowsError(try JobProfile.load(paths: paths, message: profiledMessage()))
    }

    func testProfileDoesNotChangeReleaseCompiler() throws {
        let (paths, _, _, _) = try makeEnv()
        defer { try? FileManager.default.removeItem(at: paths.home) }
        try installProfile(paths, hook: "/bin/echo")
        let profile = try XCTUnwrap(JobProfile.load(paths: paths, message: profiledMessage()))
        var env = [String: String]()
        for script in ["cargo build --release", "cargo test -r", "cargo test --profile=release",
                       "cargo test; cargo build --release", "cargo test\ncargo build", "cargo test $FLAGS",
                       "cargo build --config profile.dev.opt-level=3", "cargo clippy"] {
            profile.applyHook(to: &env, script: script, shell: nil)
            XCTAssertNil(env["RUSTC_WORKSPACE_WRAPPER"])
        }
        profile.applyHook(to: &env, script: "cargo test", shell: "custom {0}")
        XCTAssertTrue(env.isEmpty)
        env["RUSTC_WRAPPER"] = "other"
        profile.applyHook(to: &env, script: "cargo test", shell: nil)
        XCTAssertNil(env["RUSTC_WORKSPACE_WRAPPER"])
        env.removeAll()
        profile.applyHook(to: &env, script: "cargo test --locked --workspace", shell: "bash")
        XCTAssertEqual(env["RUSTC_WORKSPACE_WRAPPER"], "/bin/echo")
    }

    func testProfileHonorsWorkflowAndStepOverrides() async throws {
        let (paths, record, cfg, log) = try makeEnv()
        defer { try? FileManager.default.removeItem(at: paths.home) }
        try installProfile(paths)
        var job = profiledMessage([script("probe", """
            test "$CARGO_BUILD_JOBS" = 2
            test "$RUST_TEST_THREADS" = 7
            test "$CARGO_PROFILE_DEV_DEBUG" = 0
            test -d "$CARGO_TARGET_DIR"
            """, env: [("RUST_TEST_THREADS", "7")])])
        job.environmentVariables = [.mapping([(key: .string("CARGO_BUILD_JOBS"), value: .string("2"))])]
        let runner = JobRunner(message: job, record: record, paths: paths, config: cfg,
                               http: HTTPClient(), log: log, localSecrets: [:])
        let result = await runner.run()
        XCTAssertEqual(result.result, "succeeded")
    }

    func testMacRejectsUnsupportedContainerServicesBeforeSteps() async throws {
        let (paths, record, cfg, log) = try makeEnv()
        defer { try? FileManager.default.removeItem(at: paths.home) }
        let marker = paths.home.appendingPathComponent("ran")
        let step = script("probe", "touch '\(marker.path)'", condition: "always()")
        for container in [true, false] {
            var job = message(steps: [step])
            if container { job.jobContainer = .string("linux") }
            else { job.jobServiceContainers = .mapping([(key: .string("db"), value: .string("postgres"))]) }
            let runner = JobRunner(message: job, record: record, paths: paths, config: cfg,
                                   http: HTTPClient(), log: log, localSecrets: [:])
            let result = await runner.run()
            XCTAssertEqual(result.result, "failed")
            XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
        }
        var empty = message(steps: [step])
        empty.jobServiceContainers = .mapping([])
        let runner = JobRunner(message: empty, record: record, paths: paths, config: cfg,
                               http: HTTPClient(), log: log, localSecrets: [:])
        let result = await runner.run()
        XCTAssertEqual(result.result, "succeeded")
    }
}
