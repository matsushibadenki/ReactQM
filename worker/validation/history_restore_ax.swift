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
func capturePathWindow(_ root: AXUIElement, directory: String, filename: String, target: AXUIElement? = nil) throws {
    var pid: pid_t = 0
    AXUIElementGetPid(root, &pid)
    guard let windows = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]],
          let window = windows.first(where: { ($0[kCGWindowOwnerPID as String] as? Int32) == pid
              && ($0[kCGWindowLayer as String] as? Int) == 0 }),
          let id = window[kCGWindowNumber as String] as? UInt32 else {
        throw CheckFailure.timeout("find app window to capture")
    }
    if let visible = target ?? find(root, role: "AXGroup", label: "分子の3D表示") {
        AXUIElementPerformAction(visible, "AXScrollToVisible" as CFString)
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

struct SaddleEvidence: Decodable {
    struct Branch: Decodable {
        let converged: Bool
        let match: String?
        let reactant_rmsd_angstrom, product_rmsd_angstrom: Double
    }
    let positions: [[Double]]
    let frequencies: [Double]
    let branches: [Branch]
}

func checkSaddle(_ root: AXUIElement, expected: String) throws {
    let data = try JSONDecoder().decode(SaddleEvidence.self, from: Data(expected.utf8))
    let imaginary = data.frequencies.filter { $0 < -20 }
    let matched = Set(data.branches.filter(\.converged).compactMap(\.match))
    let confirmed = imaginary.count == 1 && matched == ["reactant", "product"]
    try waitFor("TS verification and imaginary frequencies") {
        guard let count = find(root, role: "AXGroup", label: "−20 cm⁻¹未満の虚振動") else { return false }
        return find(count, role: "AXStaticText", label: "−20 cm⁻¹未満の虚振動 \(imaginary.count)") != nil
        && find(root, role: "AXStaticText", label: confirmed ? "虚振動1つ・両端点との接続を確認" : "遷移状態の接続は未確認") != nil
        && imaginary.allSatisfy { find(root, role: "AXStaticText", label: String(format: "%.1f cm⁻¹", $0)) != nil }
    }
    for (index, branch) in data.branches.enumerated() {
        let direction = index == 0 ? "IRC 正方向" : "IRC 逆方向"
        let endpoint = !branch.converged ? "IRC未収束" : branch.match == "reactant" ? "反応物" : branch.match == "product" ? "生成物" : "端点不一致"
        let distance = branch.match == nil ? "—" : String(format: "%.3f", branch.match == "reactant" ? branch.reactant_rmsd_angstrom : branch.product_rmsd_angstrom)
        try waitFor("IRC direction, endpoint and aligned RMSD: " + direction) {
            var row = find(root, role: "AXStaticText", label: direction)
            while let item = row, attribute(item, "AXRole") as? String != "AXRow" {
                row = attribute(item, "AXParent").map { $0 as! AXUIElement }
            }
            guard let row else { return false }
            return find(row, role: "AXStaticText", label: endpoint) != nil && find(row, role: "AXStaticText", label: distance) != nil
        }
    }
    if let directory = ProcessInfo.processInfo.environment["REACTQM_TS_CAPTURE_DIR"] {
        try capturePathWindow(root, directory: directory, filename: "saddle.png")
    }
    for position in data.positions {
        try pressElement(root, label: "次の原子を選択（Enter）")
        let label = position.map { String(format: "%.3f", $0 == 0 ? 0 : $0) }.joined(separator: ", ") + " Å"
        try waitFor("wgpu saddle atom " + label) { find(root, role: "AXStaticText", label: label) != nil }
    }
}

struct MinimumEvidence: Decodable {
    let positions: [[Double]]
    let frequencies: [Double]
    let model, medium: String
    let force: Double
    let minimum: Bool
}

func checkSolutionMinimum(_ root: AXUIElement, expected: String) throws {
    let data = try JSONDecoder().decode(MinimumEvidence.self, from: Data(expected.utf8))
    guard let lowest = data.frequencies.min() else { throw CheckFailure.invalidArguments }
    let medium = data.medium == "water" ? "水" : "アセトニトリル"
    let digits = data.force == 0 ? 2 : max(0, 2 - Int(floor(log10(data.force))))
    try waitFor("PCM solvent, stationary point and force") {
        find(root, role: "AXHeading", label: data.model + " · " + medium) != nil
            && find(root, role: "AXStaticText", label: data.minimum ? "極小を確認" : "極小未確認") != nil
            && find(root, role: "AXStaticText", label: String(format: "%.1f cm⁻¹", lowest)) != nil
            && find(root, role: "AXStaticText", label: String(format: "%.*f eV/Å", digits, data.force)) != nil
    }
    try pressElement(root, label: "振動数 (cm⁻¹) · " + String(data.frequencies.count), role: "AXDisclosureTriangle")
    try waitFor("all signed solution frequencies") {
        data.frequencies.allSatisfy { find(root, role: "AXStaticText", label: String(format: "%.2f", $0)) != nil }
    }
    for position in data.positions {
        try pressElement(root, label: "次の原子を選択（Enter）")
        let xyz = position.map { String(format: "%.3f", $0 == 0 ? 0 : $0) }.joined(separator: ", ") + " Å"
        try waitFor("optimized PCM atom " + xyz) { find(root, role: "AXStaticText", label: xyz) != nil }
    }
    if let directory = ProcessInfo.processInfo.environment["REACTQM_SOLUTION_CAPTURE_DIR"] {
        try capturePathWindow(root, directory: directory, filename: "\(data.model)-\(data.medium)-\(data.minimum).png")
    }
}

func rowCells(_ root: AXUIElement, label: String) -> [AXUIElement] {
    var row = find(root, role: "AXStaticText", label: label)
    while let item = row, attribute(item, "AXRole") as? String != "AXRow" {
        row = attribute(item, "AXParent").map { $0 as! AXUIElement }
    }
    guard let row else { return [] }
    return attribute(row, "AXChildren") as? [AXUIElement] ?? []
}

func tableRowMatches(_ root: AXUIElement, label: String, cells expected: [String]) -> Bool {
    let cells = rowCells(root, label: label)
    return cells.count == expected.count + 1 && zip(cells.dropFirst(), expected).allSatisfy { cell, value in
        find(cell, role: "AXStaticText", label: value) != nil
    }
}

struct StoichiometryEvidence: Decodable {
    let conditions, equation, counts, shift: String
    let rows: [String: [String]]
}

func checkStoichiometry(_ root: AXUIElement, expected: String) throws {
    let data = try JSONDecoder().decode(StoichiometryEvidence.self, from: Data(expected.utf8))
    let title = "多化学種の熱化学"
    try waitFor("standard-state columns and reaction free energies") {
        guard let table = find(root, role: "AXTable", label: title) else { return false }
        return tableRowMatches(table, label: "kJ/mol", cells: ["1 atm", "1 M"])
            && data.rows.allSatisfy { label, cells in tableRowMatches(table, label: label, cells: cells) }
            && find(root, role: "AXStaticText", label: data.conditions) != nil
            && find(root, role: "AXStaticText", label: data.equation) != nil
    }
    try pressElement(root, label: "1 atm → 1 M 換算", role: "AXDisclosureTriangle")
    try waitFor("stoichiometric coefficient sums and standard-state correction") {
        find(root, role: "AXStaticText", label: data.counts) != nil
            && find(root, role: "AXStaticText", label: data.shift) != nil
    }
    if let directory = ProcessInfo.processInfo.environment["REACTQM_STOICHIOMETRY_CAPTURE_DIR"] {
        try capturePathWindow(root, directory: directory, filename: "stoichiometry-\(data.rows["正方向 ΔG‡"]?.first == "—" ? "association" : "exchange").png",
                              target: find(root, role: "AXTable", label: title))
    }
}

struct RefinementEvidence: Decodable {
    let method: String
    let rows: [String: [String]]
    let record: [String]
}

func checkRefinement(_ root: AXUIElement, expected: String) throws {
    let data = try JSONDecoder().decode(RefinementEvidence.self, from: Data(expected.utf8))
    let title = "高精度再評価"
    try waitFor("refinement electronic barrier columns and signed changes") {
        guard let table = find(root, role: "AXTable", label: title) else { return false }
        return tableRowMatches(table, label: "kJ/mol", cells: ["反応物 → TS", "生成物 → TS"])
            && data.rows.allSatisfy { label, cells in tableRowMatches(table, label: label, cells: cells) }
    }
    try pressElement(root, label: "高精度再評価 · 詳細", role: "AXDisclosureTriangle")
    try waitFor("baseline method, engine and job IDs") {
        data.record.allSatisfy { find(root, role: "AXStaticText", label: $0) != nil }
    }
    if let directory = ProcessInfo.processInfo.environment["REACTQM_REFINEMENT_CAPTURE_DIR"] {
        try capturePathWindow(root, directory: directory, filename: "\(data.method).png",
                              target: find(root, role: "AXTable", label: title))
    }
}

struct MethodDecisionEvidence: Decodable {
    let decision, verdict, title: String
    let reason: String?
    let values: [String: String]
    let provenance: [String]
    var stopped: Bool { ["no_budget", "below_threshold", "out_of_scope"].contains(decision) }
}

func checkAtomForces(_ root: AXUIElement, label: String, forces: [[String]]) throws {
    for (index, vector) in forces.enumerated() {
        let atom = "原子 \(index + 1)"
        if index > 0 {
            try pressElement(root, label: label, role: "AXPopUpButton")
            try pressElement(root, label: atom, role: "AXMenuItem")
        }
        try waitFor(label + " " + atom) {
            guard let table = find(root, role: "AXTable", label: label) else { return false }
            return tableRowMatches(table, label: "eV/Å", cells: ["X", "Y", "Z"])
                && tableRowMatches(table, label: atom, cells: vector)
        }
    }
}

struct MaceEvidence: Decodable {
    let capture: String
    let labels: [String]
    let forces: [[String]]
}

struct MaceReferenceEvidence: Decodable {
    let restore, capture: String
    let labels: [String]
    let forces: [[String]]
}

func checkReferenceQueue(_ args: [String]) throws {
    guard args.count >= 3, let pid = pid_t(args[1]) else { throw CheckFailure.invalidArguments }
    let root = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(root, 1)
    NSRunningApplication(processIdentifier: pid)?.activate()
    switch args[2] {
    case "reference-submit":
        guard args.count == 6, let budget = Int(args[3]), (1...2).contains(budget) else {
            throw CheckFailure.invalidArguments
        }
        try waitFor("paused reference queue") { find(root, role: "AXButton", label: "待機列を再開") != nil }
        for label in args.dropFirst(4) {
            try pressElement(root, label: label, role: "AXCheckBox")
        }
        if budget == 1 {
            try pressElement(root, label: "警告のある構造のみ", role: "AXCheckBox")
        } else {
            try pressElement(root, label: "計算件数の上限", role: "AXPopUpButton")
            try pressElement(root, label: args[3], role: "AXMenuItem")
            try waitFor("committed reference budget") {
                guard let menu = find(root, role: "AXPopUpButton", label: "計算件数の上限") else { return false }
                return attribute(menu, "AXValue") as? String == args[3]
            }
        }
        try pressElement(root, label: "MACE参照計算 · 待機列に追加")
        try waitFor("queued reference rankings", timeout: 90) {
            (1...budget).allSatisfy { find(root, role: "AXStaticText", label: "MACE参照計算 #\($0)") != nil }
        }
    case "reference-resume":
        try pressElement(root, label: "待機列を再開")
    case "reference-result":
        guard args.count == 4 else { throw CheckFailure.invalidArguments }
        let data = try JSONDecoder().decode(MaceReferenceEvidence.self, from: Data(args[3].utf8))
        try pressElement(root, label: data.restore)
        try waitFor("restored reference selection", timeout: 45) {
            let heading = find(root, role: "AXHeading", label: "MACE参照計算")
            return heading != nil && data.labels.allSatisfy { find(root, role: "AXStaticText", label: $0) != nil }
        }
        try checkAtomForces(root, label: "DFT参照力", forces: data.forces)
        if let directory = ProcessInfo.processInfo.environment["REACTQM_MACE_REFERENCE_CAPTURE_DIR"] {
            try capturePathWindow(root, directory: directory, filename: "\(data.capture).png",
                                  target: find(root, role: "AXTable", label: "DFT参照力"))
        }
        try pressElement(root, label: "プロジェクトを保存")
    default:
        throw CheckFailure.invalidArguments
    }
}

func checkMethodDecision(_ root: AXUIElement, evidence: MethodDecisionEvidence, captureKey: String) throws {
    try waitFor("restored method decision and reference values") {
        guard find(root, role: "AXHeading", label: evidence.title) != nil else { return false }
        if let reason = evidence.reason, find(root, role: "AXStaticText", label: reason) == nil { return false }
        if evidence.stopped && ["DFT", "MP2", "CCSD(T)"].contains(where: {
            find(root, role: "AXStaticText", label: "全エネルギー · " + $0) != nil
        }) {
            return false
        }
        return evidence.values.allSatisfy { label, value in
            find(root, role: "AXStaticText", label: label) != nil
                && find(root, role: "AXStaticText", label: value) != nil
        }
    }
    try pressElement(root, label: "計算記録", role: "AXDisclosureTriangle")
    try waitFor("method decision provenance") {
        evidence.provenance.allSatisfy { find(root, role: "AXStaticText", label: $0) != nil }
    }
    if let directory = ProcessInfo.processInfo.environment[captureKey] {
        try capturePathWindow(root, directory: directory, filename: "\(evidence.decision).png",
                              target: find(root, role: "AXHeading", label: evidence.title))
    }
}

struct RateEvidence: Decodable {
    let selection, conditions: String
    let rows: [String: [[String]]]
}

func checkRates(_ args: [String]) throws {
    guard args.count == 5, let pid = pid_t(args[1]) else { throw CheckFailure.invalidArguments }
    let expected = try JSONDecoder().decode([RateEvidence].self, from: Data(args[4].utf8))
    let root = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(root, 1)
    NSRunningApplication(processIdentifier: pid)?.activate()
    for item in expected {
        try pressElement(root, label: item.selection, role: "AXCheckBox")
    }
    try pressElement(root, label: "速度定数を比較 · \(expected.count)/2")
    if args[3] == "corrupt" {
        try waitFor("failed rate comparison and updated history", timeout: 90) {
            find(root, role: "AXStaticText", label: "選択した計算結果の検証に失敗したため、比較を中止しました。") != nil
                && find(root, role: "AXStaticText", label: "破損") != nil
                && find(root, role: "AXTable", label: expected[0].conditions) == nil
        }
        return
    }
    let verdict = args[3] == "partial" ? "元の遷移状態・対応する構造・電子状態の条件のいずれかが異なります。"
        : "元の遷移状態・対応する構造・電子状態の条件が一致しています。"
    try waitFor("Eyring comparison verdict", timeout: 90) {
        find(root, role: "AXStaticText", label: verdict) != nil
    }
    for item in expected {
        try waitFor(item.conditions) {
            guard let table = find(root, role: "AXTable", label: item.conditions),
                  tableRowMatches(table, label: "k (s⁻¹)", cells: ["反応物 → TS", "生成物 → TS"]) else { return false }
            return item.rows.allSatisfy { label, values in
                let cells = rowCells(table, label: label)
                return cells.count == 3 && zip(cells.dropFirst(), values).allSatisfy { cell, texts in
                    texts.allSatisfy { find(cell, role: "AXStaticText", label: $0) != nil }
                }
            }
        }
    }
    if let directory = ProcessInfo.processInfo.environment["REACTQM_RATES_CAPTURE_DIR"] {
        try capturePathWindow(root, directory: directory, filename: "rates-\(args[3]).png",
                              target: find(root, role: "AXTable", label: expected[0].conditions))
    }
}

struct ThermalEvidence: Decodable {
    let temperature: Double
    let state: String
    let quasi: Bool
    let model, medium: String?
    let missing: [String]
    let rows: [String: [Double?]]
}

func checkThermal(_ root: AXUIElement, expected: String) throws {
    let data = try JSONDecoder().decode(ThermalEvidence.self, from: Data(expected.utf8))
    let temperature = String(format: "%g", data.temperature)
    let conditions = temperature + " K · " + (data.state == "molar" ? "1 M" : "1 atm")
        + " · " + (data.quasi ? "Grimme quasi-RRHO · 100 cm⁻¹" : "RRHO")
    let roles = ["reactant": "反応物", "product": "生成物", "saddle": "遷移状態"]
    let missing = "補正未算出 · " + data.missing.compactMap { roles[$0] }.joined(separator: " / ")
    let solvent = (data.model ?? "") + " · " + (data.medium == "water" ? "水" : "アセトニトリル")
    let labels = ["zpe": "ゼロ点補正後の障壁 · 気相", "gas": "自由エネルギー障壁 · 気相", "pcm": "自由エネルギー障壁 · " + solvent]
    try waitFor("thermal conditions " + conditions) {
        find(root, role: "AXStaticText", label: conditions) != nil
    }
    try waitFor("thermal barrier column order") {
        tableRowMatches(root, label: "kJ/mol", cells: ["反応物 → TS", "生成物 → TS"])
    }
    if !data.missing.isEmpty {
        try waitFor(missing) { find(root, role: "AXStaticText", label: missing) != nil }
    }
    for (kind, values) in data.rows {
        try waitFor("thermal barrier row " + kind) {
            tableRowMatches(root, label: labels[kind]!, cells: values.map { $0.map { String(format: "%.2f", $0) } ?? "—" })
        }
    }
    if let directory = ProcessInfo.processInfo.environment["REACTQM_THERMAL_CAPTURE_DIR"] {
        try capturePathWindow(root, directory: directory, filename: "thermal-\(temperature)-\(data.state)-\(data.quasi).png")
    }
}

struct SolutionPathEvidence: Decodable {
    struct Branch: Decodable {
        let length: Int
        let match: String
        let hydrogen: [[Double]]
    }
    let gas, solution: [Double]
    let branches: [Branch]
}

func checkSolutionIrc(_ root: AXUIElement, expected: String) throws {
    let path = try JSONDecoder().decode(SolutionPathEvidence.self, from: Data(expected.utf8))
    for (name, barriers) in [("気相（保存済みCI-NEB端点）", path.gas), ("C-PCM · 水", path.solution)] {
        try waitFor("electronic barriers " + name) {
            tableRowMatches(root, label: name, cells: barriers.map { String(format: "%.2f", $0) })
        }
    }
    try waitFor("first solvent IRC frame from the renderer", timeout: 40) {
        find(root, role: "AXStaticText", label: "IRC 正方向 · 1/\(path.branches[0].length)") != nil
    }
    for (i, symbol) in ["C", "N", "H"].enumerated() {
        try pressElement(root, label: "次の原子を選択（Enter）")
        try waitFor("select PCM atom " + symbol) {
            find(root, role: "AXStaticText", label: "\(symbol) · 原子 \(i + 1)") != nil
        }
    }
    for i in [0, 1, 0] {
        let branch = path.branches[i]
        let direction = i == 0 ? "IRC 正方向" : "IRC 逆方向"
        let button = direction + " → " + (branch.match == "reactant" ? "反応物" : "生成物")
        try waitFor("select " + button) {
            for role in ["AXToggleButton", "AXButton", "AXCheckBox"] {
                if let element = find(root, role: role, label: button) {
                    return AXUIElementPerformAction(element, kAXPressAction as CFString) == .success
                }
            }
            return false
        }
        for (j, frame) in [1, 2, branch.length].enumerated() {
            if j == 1 {
                try pressElement(root, label: "次のIRCフレーム")
            } else if j == 2 {
                try pressElement(root, label: "IRC終点")
            }
            let xyz = branch.hydrogen[j].map { String(format: "%.3f", $0 == 0 ? 0 : $0) }.joined(separator: ", ") + " Å"
            try waitFor("IRC frame and rendered H " + xyz) {
                find(root, role: "AXStaticText", label: "\(direction) · \(frame)/\(branch.length)") != nil
                    && find(root, role: "AXStaticText", label: xyz) != nil
            }
        }
        if let directory = ProcessInfo.processInfo.environment["REACTQM_IRC_CAPTURE_DIR"] {
            try capturePathWindow(root, directory: directory, filename: "solution-irc-\(i).png")
        }
    }
}

func check() throws {
    let args = CommandLine.arguments
    guard (4...5).contains(args.count), let pid = pid_t(args[1]), ["valid", "invalid", "vibrations", "neb", "transition", "solution-irc", "solution", "thermal", "stoichiometry", "refinement", "xtb-followup", "escalation", "mace"].contains(args[2]) else {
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
    let methodDecision: MethodDecisionEvidence?
    if ["xtb-followup", "escalation"].contains(args[2]) {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        let evidence = try JSONDecoder().decode(MethodDecisionEvidence.self, from: Data(args[4].utf8))
        try waitFor("method verdict in history") {
            find(root, role: "AXStaticText", label: evidence.verdict) != nil
                && find(root, role: "AXStaticText", label: evidence.stopped ? "判定完了" : "収束済み") != nil
        }
        methodDecision = evidence
    } else {
        methodDecision = nil
    }
    if args[2] == "mace" {
        try waitFor("inference status in history") {
            find(root, role: "AXStaticText", label: "推論完了") != nil
        }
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
    if args[2] == "mace" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        let data = try JSONDecoder().decode(MaceEvidence.self, from: Data(args[4].utf8))
        try waitFor("MACE energy, distance ratios and model force disagreement") {
            data.labels.allSatisfy { find(root, role: "AXStaticText", label: $0) != nil }
                && find(root, role: "AXStaticText", label: "収束済み") == nil
        }
        try checkAtomForces(root, label: "原子ごとの力", forces: data.forces)
        if let directory = ProcessInfo.processInfo.environment["REACTQM_MACE_CAPTURE_DIR"] {
            try capturePathWindow(root, directory: directory, filename: "\(data.capture).png",
                                  target: find(root, role: "AXStaticText", label: "連結に必要な距離比"))
        }
    }
    if args[2] == "thermal" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkThermal(root, expected: args[4])
    }
    if args[2] == "stoichiometry" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkStoichiometry(root, expected: args[4])
    }
    if args[2] == "refinement" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkRefinement(root, expected: args[4])
    }
    if let methodDecision {
        try checkMethodDecision(root, evidence: methodDecision,
                                captureKey: args[2] == "escalation" ? "REACTQM_ESCALATION_CAPTURE_DIR" : "REACTQM_XTB_CAPTURE_DIR")
    }
    if args[2] == "solution" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkSolutionMinimum(root, expected: args[4])
    }
    if args[2] == "solution-irc" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkSolutionIrc(root, expected: args[4])
    }
    if args[2] == "transition" {
        guard args.count == 5 else { throw CheckFailure.invalidArguments }
        try checkSaddle(root, expected: args[4])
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
        setlinebuf(stdout)
        dumpWindow(root)
    } else if CommandLine.arguments.count > 2, CommandLine.arguments[2] == "rates" {
        try checkRates(CommandLine.arguments)
    } else if CommandLine.arguments.count > 2, CommandLine.arguments[2].hasPrefix("reference-") {
        try checkReferenceQueue(CommandLine.arguments)
    } else if CommandLine.arguments.count > 2, ["barriers", "invalid-barriers"].contains(CommandLine.arguments[2]) {
        try checkBarriers(CommandLine.arguments)
    } else {
        try check()
    }
} catch {
    fputs("macOS history UI check failed: \(error)\n", stderr)
    exit(1)
}
