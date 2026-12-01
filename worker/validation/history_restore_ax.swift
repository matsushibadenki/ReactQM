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

func pressElement(_ root: AXUIElement, label: String, role: String = "AXButton") throws {
    try waitFor("press " + label) {
        guard let element = find(root, role: role, label: label),
              attribute(element, "AXEnabled") as? Bool == true else { return false }
        return AXUIElementPerformAction(element, kAXPressAction as CFString) == .success
    }
}

func checkBarriers(_ args: [String]) throws {
    guard args.count == 7, let pid = pid_t(args[1]) else { throw CheckFailure.invalidArguments }
    let root = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(root, 1)
    NSRunningApplication(processIdentifier: pid)?.activate()
    let valid = args[2] == "barriers"
    let prefix = "障壁比較に選択: H3 exchange · "
    if valid {
        try pressElement(root, label: prefix + "CI-NEB · " + args[3], role: "AXCheckBox")
    }
    try pressElement(root, label: prefix + "遷移状態 · " + args[4], role: "AXCheckBox")
    try pressElement(root, label: valid ? "障壁を比較 · 2/2" : "障壁を比較 · 1/2")
    func shows(_ label: String) -> Bool {
        return find(root, role: "AXStaticText", label: label) != nil
    }
    try waitFor("barrier comparison", timeout: 90) {
        if valid {
            return shows(args[5]) && shows(args[6]) && shows("虚振動1つ・両端点との接続を確認")
                && shows("端点の順序・構造と計算条件が一致しています。")
        }
        return shows("選択した計算結果の検証に失敗したため、比較を中止しました。") && shows("破損")
            && !shows("虚振動1つ・両端点との接続を確認")
    }
}

struct PathImage: Decodable {
    let position: [Double]
    let energy: Double
    let force: Double
}

// Optional visual evidence. Capture only the app window owned by this test process.
func capturePathWindow(_ root: AXUIElement, directory: String, filename: String) throws {
    var pid: pid_t = 0
    AXUIElementGetPid(root, &pid)
    guard let windows = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]],
          let window = windows.first(where: { ($0[kCGWindowOwnerPID as String] as? Int32) == pid
              && ($0[kCGWindowLayer as String] as? Int) == 0 }),
          let id = window[kCGWindowNumber as String] as? UInt32 else {
        throw CheckFailure.timeout("find app window to capture")
    }
    if let viewport = find(root, role: "AXGroup", label: "分子の3D表示") {
        AXUIElementPerformAction(viewport, "AXScrollToVisible" as CFString)
    }
    let folder = URL(fileURLWithPath: directory, isDirectory: true)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    let capture = Process()
    capture.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    capture.arguments = ["-x", "-o", "-l", String(id), folder.appendingPathComponent(filename).path]
    try capture.run()
    capture.waitUntilExit()
    guard capture.terminationStatus == 0 else { throw CheckFailure.timeout("capture app window") }
}

func checkPathImages(_ root: AXUIElement, name: String, expected: String) throws {
    let images = try JSONDecoder().decode([PathImage].self, from: Data(expected.utf8))
    guard images.count == 5 else { throw CheckFailure.invalidArguments }

    func button(_ number: Int) -> AXUIElement? {
        let label = "経路イメージ \(number)"
        return find(root, role: "AXToggleButton", label: label)
            ?? find(root, role: "AXButton", label: label)
            ?? find(root, role: "AXCheckBox", label: label)
    }

    func selected(_ number: Int) -> Bool {
        guard let element = button(number) else { return false }
        return (attribute(element, "AXValue") as? NSNumber)?.boolValue == true
    }

    try waitFor("first path image selected after restore") { selected(1) }
    for atom in 1...2 {
        try pressElement(root, label: "次の原子を選択（Enter）")
        try waitFor("selected atom \(atom)") {
            find(root, role: "AXStaticText", label: "H · 原子 \(atom)") != nil
        }
    }

    for (step, number) in [1, 5, 3, 2, 4, 1, 3].enumerated() {
        let image = images[number - 1]
        if number != 1 || !selected(1) {
            guard let element = button(number),
                  AXUIElementPerformAction(element, kAXPressAction as CFString) == .success else {
                throw CheckFailure.timeout("select path image \(number)")
            }
        }
        try waitFor("image \(number), HDF5 position, energy and maximum force") {
            guard selected(number), let element = button(number) else { return false }
            var row: AXUIElement? = element
            while let item = row, attribute(item, "AXRole") as? String != "AXRow" {
                row = attribute(item, "AXParent").map { $0 as! AXUIElement }
            }
            guard let row else { return false }
            let energy = String(format: "%.8f", image.energy)
            // The table displays maximum force to three significant digits.
            let digits = image.force == 0 ? 2 : max(0, 2 - Int(floor(log10(image.force))))
            let force = String(format: "%.*f", digits, image.force)
            let position = image.position.map { String(format: "%.3f", $0 == 0 ? 0 : $0) }.joined(separator: ", ") + " Å"
            return find(row, role: "AXStaticText", label: energy) != nil
                && find(row, role: "AXStaticText", label: force) != nil
                && find(root, role: "AXStaticText", label: position) != nil
        }
        if let directory = ProcessInfo.processInfo.environment["REACTQM_NEB_CAPTURE_DIR"] {
            try capturePathWindow(root, directory: directory, filename: "\(name)-\(step)-\(number).png")
        }
    }
}

func check() throws {
    let args = CommandLine.arguments
    guard (4...5).contains(args.count), let pid = pid_t(args[1]), ["valid", "invalid", "vibrations", "neb"].contains(args[2]) else {
        throw CheckFailure.invalidArguments
    }
    let root = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(root, 1)
    NSRunningApplication(processIdentifier: pid)?.activate()

    func press(_ label: String) throws { try pressElement(root, label: label) }

    try press("H₂Oサンプルを読み込む")
    try waitFor("H₂O without a result") {
        find(root, role: "AXHeading", label: "H₂O") != nil
        && find(root, role: "AXStaticText", label: "結果なし") != nil
    }
    try press("検証して結果を復元")
    let restoreStarted = ProcessInfo.processInfo.systemUptime
    if args[2] != "invalid" {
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
    if args[2] == "neb" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkPathImages(root, name: args[3], expected: args[4])
    }
    if args[2] == "vibrations" {
        if args.count == 5 {
            try waitFor("restored IR intensity") {
                find(root, role: "AXStaticText", label: args[4]) != nil
            }
        }
        try press("振動モードを再生")
        Thread.sleep(forTimeInterval: 1)
        try press("振動モードを停止")
        try waitFor("mode playback stopped") {
            find(root, role: "AXButton", label: "振動モードを再生") != nil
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
    } else if CommandLine.arguments.count > 2, ["barriers", "invalid-barriers"].contains(CommandLine.arguments[2]) {
        try checkBarriers(CommandLine.arguments)
    } else {
        try check()
    }
} catch {
    fputs("macOS history UI check failed: \(error)\n", stderr)
    exit(1)
}
