import Foundation
import Yams

/// A trusted, local plan. Tasks use argv directly and inherit the caller's working directory.
public struct PipelinePlan: Sendable {
    struct Step: Sendable {
        let command: [String]
        let needs: [String]
        let env: [String: String]
    }

    let steps: [String: Step]
    let env: [String: String]
    let parallelism: Int

    public init(yaml: String) throws {
        // Yams errors can quote the input, including environment values. Keep those out of CI output.
        guard let root = try? Yams.compose(yaml: yaml) else {
            throw WorkerError("Expected a single YAML or JSON pipeline document.")
        }
        let plan = try Self.fields(root, allowed: ["version", "parallelism", "env", "tasks"])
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
        for (id, node) in tasks {
            guard id.range(of: #"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\z"#, options: .regularExpression) != nil else {
                throw WorkerError("Invalid pipeline task name.")
            }
            let fields = try Self.fields(node, allowed: ["command", "env", "needs"])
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

    private static func environment(_ node: Node?) throws -> [String: String] {
        guard let node else { return [:] }
        let values = try fields(node)
        for key in values.keys where key.range(of: #"\A[A-Za-z_][A-Za-z0-9_]*\z"#, options: .regularExpression) == nil {
            throw WorkerError("Invalid pipeline environment variable name.")
        }
        return try values.mapValues(string)
    }
}
