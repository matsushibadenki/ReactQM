import AppKit
import ApplicationServices

enum CheckFailure: Error {
    case timeout(String)
    case invalidArguments
}

func attribute(_ element: AXUIElement, _ name: String) -> AnyObject? {
    var value: CFTypeRef?
    AXUIElementCopyAttributeValue(element, name as CFString, &value)
    return value
}

func find(_ root: AXUIElement, role: String, label: String, depth: Int = 0) -> AXUIElement? {
    guard depth < 45 else { return nil }
    let currentRole = attribute(root, "AXRole") as? String
    if currentRole == "AXMenuBar" { return nil }
    if currentRole == role {
        let labels = ["AXTitle", "AXDescription", "AXValue"].compactMap {
            attribute(root, $0) as? String
        }
        if labels.contains(where: { $0 == label || $0.hasPrefix(label + ":") }) {
            return root
        }
    }
    for child in attribute(root, "AXChildren") as? [AXUIElement] ?? [] {
        if let match = find(child, role: role, label: label, depth: depth + 1) {
            return match
        }
    }
    return nil
}

func dumpWindow(_ element: AXUIElement, depth: Int = 0) {
    guard depth < 45 else { return }
    let role = attribute(element, "AXRole") as? String ?? "unknown"
    if role == "AXMenuBar" { return }
    let labels = ["AXTitle", "AXDescription", "AXValue"].compactMap {
        attribute(element, $0) as? String
    }
    let enabled = attribute(element, "AXEnabled") as? Bool
    print(String(repeating: " ", count: depth) + role, labels.joined(separator: " | "),
          enabled.map { "enabled=\($0)" } ?? "")
    for child in attribute(element, "AXChildren") as? [AXUIElement] ?? [] {
        dumpWindow(child, depth: depth + 1)
    }
}

func waitFor(_ description: String, timeout: TimeInterval = 25, _ condition: () -> Bool) throws {
    let deadline = ProcessInfo.processInfo.systemUptime + timeout
    repeat {
        if condition() { return }
        Thread.sleep(forTimeInterval: 0.15)
    } while ProcessInfo.processInfo.systemUptime < deadline
    throw CheckFailure.timeout(description)
}

func check() throws {
    let args = CommandLine.arguments
    guard args.count == 4, let pid = pid_t(args[1]), ["valid", "invalid"].contains(args[2]) else {
        throw CheckFailure.invalidArguments
    }
    let root = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(root, 1)
    NSRunningApplication(processIdentifier: pid)?.activate()

    func press(_ label: String) throws {
        try waitFor("press \(label)") {
            guard let button = find(root, role: "AXButton", label: label),
                  attribute(button, "AXEnabled") as? Bool == true else { return false }
            return AXUIElementPerformAction(button, kAXPressAction as CFString) == .success
        }
    }

    try press("H₂Oサンプルを読み込む")
    try waitFor("H₂O without a result") {
        find(root, role: "AXHeading", label: "H₂O") != nil
        && find(root, role: "AXStaticText", label: "結果なし") != nil
    }
    try press("検証して結果を復元")
    let restoreStarted = ProcessInfo.processInfo.systemUptime
    if args[2] == "valid" {
        // The restore may spend up to 30 seconds in the HDF5 Worker.
        // The saved project independently verifies that the calculation was attached.
        try waitFor("restored molecule heading: \(args[3])", timeout: 40) {
            find(root, role: "AXHeading", label: args[3]) != nil
        }
    } else {
        try waitFor("corrupt history row, disabled restore, and unchanged H₂O", timeout: 40) {
            guard let button = find(root, role: "AXButton", label: "検証して結果を復元") else {
                return false
            }
            return attribute(button, "AXEnabled") as? Bool == false
                && find(root, role: "AXStaticText", label: "破損") != nil
                && find(root, role: "AXStaticText",
                        label: "計算成果物が見つからないか、変更・破損しています。復元を停止しました。") != nil
                && find(root, role: "AXHeading", label: "H₂O") != nil
                && find(root, role: "AXStaticText", label: "結果なし") != nil
        }
    }
    let elapsed = ProcessInfo.processInfo.systemUptime - restoreStarted
    print(String(format: "Expected restore UI state in %.2f s (%@)", elapsed, args[3]))
    try press("プロジェクトを保存")
}

guard AXIsProcessTrusted() else {
    fputs("Accessibility permission is required for the process running this test.\n", stderr)
    exit(1)
}
do {
    if CommandLine.arguments.count == 3, CommandLine.arguments[2] == "dump",
       let pid = pid_t(CommandLine.arguments[1]) {
        let root = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(root, 1)
        dumpWindow(root)
    } else {
        try check()
    }
} catch {
    fputs("macOS history UI check failed: \(error)\n", stderr)
    exit(1)
}
