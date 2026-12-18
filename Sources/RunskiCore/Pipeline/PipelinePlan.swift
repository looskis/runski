import Foundation
import Yams

/// A trusted, local plan. Tasks use argv directly and inherit the caller's working directory.
public struct PipelinePlan: Sendable {
    struct Step: Sendable {
        let command: [String]
        let needs: [String]
        var env: [String: String]
    }

    let steps: [String: Step]
    let env: [String: String]
    let parallelism: Int

    public init(yaml: String) throws {
        // Yams errors can quote the input, including environment values. Keep those out of CI output.
        guard let root = try? Yams.compose(yaml: yaml) else {
            throw WorkerError("Expected a single YAML or JSON pipeline document.")
        }
        let plan = try Self.fields(root, allowed: ["version", "parallelism", "env", "tasks", "workerPool"])
        guard plan["version"]?.int == 1 else { throw WorkerError("Expected pipeline version 1.") }
        guard let limit = plan["parallelism"]?.int, (1...128).contains(limit) else {
            throw WorkerError("Pipeline parallelism must be between 1 and 128.")
        }
        parallelism = limit
        env = try Self.environment(plan["env"])
        let tasks = try Self.fields(plan["tasks"])
        guard !tasks.isEmpty, Set(tasks.keys.map { $0.lowercased() }).count == tasks.count else {
            throw WorkerError("Provide at least one task and use unique names ignoring case.")
        }
        var parsed = [String: Step]()
        var weights = [String: Int]()
        for (id, node) in tasks {
            guard id.range(of: #"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\z"#, options: .regularExpression) != nil else {
                throw WorkerError("Invalid pipeline task name.")
            }
            let fields = try Self.fields(node, allowed: ["command", "env", "needs", "weight"])
            if let weight = fields["weight"] {
                weights[id] = try Self.positiveInteger(weight, "weight", limit: Int(Int32.max))
            }
            let command = try Self.strings(fields["command"])
            guard command.first?.hasPrefix("/") == true else {
                throw WorkerError("Task '\(id)' needs an absolute executable path as the first command argument.")
            }
            let needs = fields["needs"] == nil ? [] : try Self.strings(fields["needs"])
            guard Set(needs).count == needs.count, needs.allSatisfy({ tasks[$0] != nil }) else {
                throw WorkerError("Task '\(id)' has duplicate or unknown dependencies.")
            }
            parsed[id] = try Step(command: command, needs: needs, env: Self.environment(fields["env"]))
        }

        if let pool = plan["workerPool"] {
            try Self.assignWorkers(pool, weights: weights, planEnv: env, steps: &parsed)
        } else if !weights.isEmpty {
            throw WorkerError("Task weights require a workerPool.")
        }

        // Validate the whole graph before even the independent branches can start.
        var pending = parsed
        while !pending.isEmpty {
            let ready = pending.filter { $0.value.needs.allSatisfy { pending[$0] == nil } }
            guard !ready.isEmpty else { throw WorkerError("Pipeline dependencies contain a cycle.") }
            for id in ready.keys { pending.removeValue(forKey: id) }
        }
        steps = parsed
    }

    private static func fields(_ node: Node?, allowed: Set<String>? = nil) throws -> [String: Node] {
        guard let pairs = node?.mapping else { throw WorkerError("Expected a pipeline mapping.") }
        var result = [String: Node]()
        for (key, value) in pairs {
            guard let name = key.scalar?.string, result[name] == nil, allowed?.contains(name) ?? true else {
                throw WorkerError("Invalid, duplicate or unsupported pipeline key.")
            }
            result[name] = value
        }
        return result
    }

    private static func string(_ value: Node) throws -> String {
        guard let scalar = value.scalar, scalar.style != .plain || value.tag == Tag(.str),
              !scalar.string.utf8.contains(0) else {
            throw WorkerError("Use strings without NUL in arguments and environment variables. Quote numbers and booleans.")
        }
        return scalar.string
    }

    private static func strings(_ node: Node?) throws -> [String] {
        guard let values = node?.sequence else { throw WorkerError("Expected an array of strings.") }
        return try values.map(string)
    }

    private static func positiveInteger(_ node: Node?, _ key: String, limit: Int = 4096) throws -> Int {
        guard let node, let scalar = node.scalar, scalar.style == .plain, node.tag == Tag(.int),
              scalar.string.utf8.allSatisfy({ (48...57).contains($0) }),
              let number = Int(scalar.string), (1...limit).contains(number) else {
            throw WorkerError("Pipeline \(key) must be a decimal integer between 1 and \(limit).")
        }
        return number
    }

    private static func validVariable(_ key: String) -> Bool {
        key.range(of: #"\A[A-Za-z_][A-Za-z0-9_]*\z"#, options: .regularExpression) != nil
    }

    /// Split the fixed pool at plan validation time, independently of launch order.
    private static func assignWorkers(_ node: Node, weights: [String: Int], planEnv: [String: String],
                                      steps: inout [String: Step]) throws {
        let pool = try fields(node, allowed: ["budget", "min", "max", "env"])
        let budget = try positiveInteger(pool["budget"], "workerPool.budget")
        let minimum = try positiveInteger(pool["min"], "workerPool.min")
        let maximum = try positiveInteger(pool["max"], "workerPool.max")
        guard let variable = pool["env"], let key = try? string(variable), validVariable(key) else {
            throw WorkerError("workerPool.env must name an environment variable.")
        }
        guard planEnv[key] == nil, weights.keys.allSatisfy({ steps[$0]?.env[key] == nil }) else {
            throw WorkerError("The plan or a weighted task already defines the worker pool variable.")
        }
        guard !weights.isEmpty, minimum <= maximum, weights.count <= budget,
              weights.count * minimum <= budget, budget <= weights.count * maximum else {
            throw WorkerError("Worker budget must fit the requested bounds across at least one weighted task.")
        }
        // Compare weight / workers by cross-multiplication. The validated bounds
        // keep both products well within Int64. The first task wins an exact tie.
        let participants = weights.sorted { $0.key < $1.key }
        var counts = Array(repeating: minimum, count: participants.count)
        for _ in 0..<(budget - participants.count * minimum) {
            var best: Int?
            for i in participants.indices where counts[i] < maximum {
                if let j = best, participants[i].value * counts[j] <= participants[j].value * counts[i] {
                    continue
                }
                best = i
            }
            guard let best else { throw WorkerError("No eligible worker pool task.") }
            counts[best] += 1
        }
        for (i, task) in participants.enumerated() {
            steps[task.key]?.env[key] = String(counts[i])
        }
    }

    private static func environment(_ node: Node?) throws -> [String: String] {
        guard let node else { return [:] }
        let values = try fields(node)
        for key in values.keys where !validVariable(key) {
            throw WorkerError("Invalid pipeline environment variable name.")
        }
        return try values.mapValues(string)
    }
}
