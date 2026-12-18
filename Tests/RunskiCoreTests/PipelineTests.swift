import Darwin
import XCTest
@testable import RunskiCore

final class PipelineTests: XCTestCase {
    private func output() -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("pipeline-\(UUID().uuidString)")
        addTeardownBlock { try? FileManager.default.removeItem(at: url) }
        return url
    }

    private func mode(_ file: URL) throws -> Int {
        let attrs = try FileManager.default.attributesOfItem(atPath: file.path)
        return try XCTUnwrap(attrs[.posixPermissions] as? Int)
    }

    func testInvalidPlansFailBeforeLaunching() {
        for tasks in [
            "{}", "{a: {command: []}}", "{a: {command: [sh]}}", "{a: {command: [/bin/sh, null]}}",
            "{a: {command: [/bin/sh], needs: [x]}}",
            "{a: {command: [/bin/sh], needs: [a]}}",
            "{a: {command: [/bin/sh]}, b: {command: [/bin/sh], needs: [a, a]}}",
            "{a: {command: [/bin/sh], needs: [b]}, b: {command: [/bin/sh], needs: [a]}}",
            "{a: {command: [/bin/sh], need: []}}",
            "{a: {command: [/bin/sh], env: {BAD-NAME: x}}}",
            "{a: {command: [/bin/sh]}, A: {command: [/bin/sh]}}",
            "{a: {command: [/bin/sh]}, a: {command: [/bin/sh]}}",
            "{../a: {command: [/bin/sh]}}", #"{a: {command: [/bin/sh, "x\0y"]}}"#
        ] {
            XCTAssertThrowsError(try PipelinePlan(yaml: "version: 1\nparallelism: 2\ntasks: \(tasks)"), tasks)
        }
        for options in ["version: 1\nparallelism: 0", "version: 1\nparallelism: 129",
                        "version: 2\nparallelism: 1", "version: 1", "parallelism: 2"] {
            XCTAssertThrowsError(try PipelinePlan(yaml: options + "\ntasks: {a: {command: [/bin/sh]}}"))
        }
    }

    func testGraphTimingLogsAndEnvironment() async throws {
        let directory = output()
        let plan = try PipelinePlan(yaml: """
        version: 1
        parallelism: 2
        env: {FIRST: plan, SECOND: original}
        tasks:
          a:
            command: [/bin/sh, -c, 'echo "$FIRST/$SECOND"; echo private-output >&2; sleep 0.25']
            env: {SECOND: task}
          b:
            command: [/bin/sh, -c, 'sleep 0.25']
          c:
            command: [/bin/echo, 'one two', '$FIRST']
            needs: [a, b]
        """)
        let report = try await plan.run(output: directory)
        XCTAssertTrue(report.success)
        XCTAssertEqual(report.tasks.count, 3)
        let a = try XCTUnwrap(report.tasks["a"]), b = try XCTUnwrap(report.tasks["b"])
        let c = try XCTUnwrap(report.tasks["c"])
        XCTAssertEqual(a.exit, 0)
        XCTAssertLessThan(try XCTUnwrap(a.start_s), try XCTUnwrap(b.end_s))
        XCTAssertLessThan(try XCTUnwrap(b.start_s), try XCTUnwrap(a.end_s))
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(c.start_s), max(try XCTUnwrap(a.end_s), try XCTUnwrap(b.end_s)))
        XCTAssertGreaterThanOrEqual(report.elapsed_s, try XCTUnwrap(c.end_s))
        XCTAssertEqual(try String(contentsOf: directory.appendingPathComponent("a.log")), "plan/task\nprivate-output\n")
        XCTAssertEqual(try String(contentsOf: directory.appendingPathComponent("c.log")), "one two $FIRST\n")
        let json = try String(contentsOf: directory.appendingPathComponent("report.json"))
        XCTAssertFalse(json.contains("private-output"))
        XCTAssertFalse(json.contains("/bin/sh"))
        XCTAssertEqual(try mode(directory), 0o700)
        for file in ["report.json", "a.log", "b.log", "c.log"] {
            XCTAssertEqual(try mode(directory.appendingPathComponent(file)), 0o600)
        }
        do {
            _ = try await plan.run(output: directory)
            XCTFail("Reused an existing output directory")
        } catch {
            XCTAssertEqual(try String(contentsOf: directory.appendingPathComponent("report.json")), json)
        }
    }

    func testFailureSkipsOnlyDownstreamTasks() async throws {
        let plan = try PipelinePlan(yaml: """
        {"version":1, "parallelism":1, "tasks":{
          "a":{"command":["/bin/sh","-c","exit 23"]},
          "b":{"command":["/bin/echo","blocked"],"needs":["a"]},
          "c":{"command":["/bin/echo","blocked"],"needs":["b"]},
          "d":{"command":["/bin/echo","ok"]},
          "e":{"command":["/no-such-directory/no-such-executable"]}
        }}
        """)
        let directory = output()
        let report = try await plan.run(output: directory)
        XCTAssertFalse(report.success)
        XCTAssertEqual(report.tasks["a"]?.exit, 23)
        XCTAssertEqual(report.tasks["b"]?.status, .skipped)
        XCTAssertEqual(report.tasks["c"]?.status, .skipped)
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.appendingPathComponent("c.log").path))
        XCTAssertEqual(report.tasks["d"]?.status, .success)
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(report.tasks["d"]?.start_s), try XCTUnwrap(report.tasks["a"]?.end_s))
        XCTAssertEqual(report.tasks["e"]?.status, .failure)
        XCTAssertNotNil(report.tasks["e"]?.error)
    }

    func testCancellationStopsProcessGroup() async throws {
        let directory = output()
        let plan = try PipelinePlan(yaml: """
        version: 1
        parallelism: 1
        tasks:
          a:
            command: [/bin/sh, -c, 'trap "" TERM; sleep 60 & echo $!; wait']
          b:
            command: [/bin/echo, blocked]
        """)
        let execution = Task { try await plan.run(output: directory) }
        defer { execution.cancel() }
        var child: pid_t?
        for _ in 0..<200 {
            if let value = try? String(contentsOf: directory.appendingPathComponent("a.log")) {
                child = pid_t(value.trimmingCharacters(in: .whitespacesAndNewlines))
            }
            if child != nil { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        let pid = try XCTUnwrap(child)
        execution.cancel()
        let report = try await execution.value
        XCTAssertFalse(report.success)
        XCTAssertEqual(report.tasks["a"]?.status, .cancelled)
        XCTAssertEqual(report.tasks["b"]?.status, .cancelled)
        for _ in 0..<100 where kill(pid, 0) == 0 { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(kill(pid, 0), -1)
    }
}
