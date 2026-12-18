import XCTest
@testable import RunskiCore

final class WorkerPoolTests: XCTestCase {
    func testExecutionUsesWeightedAssignmentsAndLeavesOtherTasksAlone() async throws {
        let plan = try PipelinePlan(yaml: """
        version: 1
        parallelism: 3
        workerPool: {budget: 9, min: 2, max: 4, env: EXAMPLE_POOL_THREADS}
        tasks:
          first:
            weight: 100
            command: [/usr/bin/printenv, EXAMPLE_POOL_THREADS]
          second:
            weight: 60
            command: [/usr/bin/printenv, EXAMPLE_POOL_THREADS]
          third:
            weight: 10
            command: [/usr/bin/printenv, EXAMPLE_POOL_THREADS]
          join:
            needs: [first, second, third]
            command: [/bin/echo, complete]
        """)
        XCTAssertNil(plan.steps["join"]?.env["EXAMPLE_POOL_THREADS"])
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let report = try await plan.run(output: directory)
        XCTAssertTrue(report.success)
        for (id, count) in ["first": 4, "second": 3, "third": 2] {
            XCTAssertEqual(try String(contentsOf: directory.appendingPathComponent("\(id).log")), "\(count)\n")
        }
    }

    func testTieBreakIsStableAndCapsAreEnforced() throws {
        // At 2 workers on b its score equals a's. The extra worker goes to a.
        let plan = try PipelinePlan(yaml: """
        version: 1
        parallelism: 1
        workerPool: {budget: 4, min: 1, max: 3, env: THREADS}
        tasks:
          b: {weight: 200, command: [/bin/echo]}
          a: {weight: 100, command: [/bin/echo]}
        """)
        XCTAssertEqual(plan.steps["a"]?.env["THREADS"], "2")
        XCTAssertEqual(plan.steps["b"]?.env["THREADS"], "2")
    }

    func testFixedPoolSizeAndBounds() throws {
        let plan = try PipelinePlan(yaml: """
        {"version":1,"parallelism":1,
         "workerPool":{"budget":4,"min":2,"max":2,"env":"THREADS"},
         "tasks":{"a":{"weight":2147483647,"command":["/bin/echo"]},
                  "b":{"weight":1,"command":["/bin/echo"]}}}
        """)
        XCTAssertEqual(plan.steps["a"]?.env["THREADS"], "2")
        XCTAssertEqual(plan.steps["b"]?.env["THREADS"], "2")
    }

    func testInvalidPoolsAndConflicts() {
        let header = "version: 1\nparallelism: 2\n"
        let pool = "workerPool: {budget: 2, min: 1, max: 3, env: THREADS}\n"
        let tasks = "tasks: {a: {weight: 1, command: [/bin/echo]}}\n"
        for bad in ["0", "-1", "2.3", "null", "true", "'2'", "2147483648", "9999999999999999999999999"] {
            XCTAssertThrowsError(try PipelinePlan(yaml: header + pool + tasks.replacingOccurrences(of: "weight: 1", with: "weight: \(bad)")), bad)
        }
        for invalid in [
            tasks,
            pool + "tasks: {a: {command: [/bin/echo]}}",
            pool + tasks + "env: {THREADS: override}",
            pool + "tasks: {a: {weight: 1, command: [/bin/echo], env: {THREADS: override}}}",
            pool.replacingOccurrences(of: "THREADS", with: "bad-name") + tasks,
            pool.replacingOccurrences(of: "max: 3", with: "max: 1") + tasks,
            pool.replacingOccurrences(of: "min: 1", with: "min: 3") + tasks,
            pool.replacingOccurrences(of: "min: 1", with: "min: 0") + tasks,
            pool.replacingOccurrences(of: "min: 1", with: "min: 4") + tasks,
            pool.replacingOccurrences(of: "max: 3", with: "max: 4097") + tasks,
            pool.replacingOccurrences(of: "max: 3", with: "many: 3") + tasks,
            pool.replacingOccurrences(of: "budget: 2", with: "budget: 0") + tasks,
            pool.replacingOccurrences(of: "budget: 2", with: "budget: 1.5") + tasks,
        ] {
            XCTAssertThrowsError(try PipelinePlan(yaml: header + invalid), invalid)
        }
    }
}
