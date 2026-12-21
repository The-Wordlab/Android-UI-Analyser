import XCTest

// A one-shot XCUITest entry point. No listener, app launch, activation or retry.
final class Tap: XCTestCase {
    @MainActor
    func testTap() throws {
        continueAfterFailure = false
        let env = ProcessInfo.processInfo.environment
        guard let bundle = env["AUA_TAP_APP"], !bundle.isEmpty else {
            let runner = Bundle.main.bundleIdentifier ?? ""
            throw XCTSkip("AuATap is installed. Set runner to \(runner) in the AuA config.")
        }
        guard let x = Int(env["AUA_TAP_X"] ?? ""),
              let y = Int(env["AUA_TAP_Y"] ?? ""),
              let width = Int(env["AUA_TAP_WIDTH"] ?? ""),
              let height = Int(env["AUA_TAP_HEIGHT"] ?? ""),
              x >= 0, x < width, y >= 0, y < height else {
            return XCTFail("Invalid screenshot coordinates")
        }

        let app = XCUIApplication(bundleIdentifier: bundle)
        guard app.wait(for: .runningForeground, timeout: 1) else {
            return XCTFail("AuA requires the selected app in the foreground")
        }
        let image = XCUIScreen.main.screenshot().image
        let frame = app.frame
        guard image.size.width * image.scale == CGFloat(width),
              image.size.height * image.scale == CGFloat(height),
              frame.origin == .zero, frame.width > 0, frame.height > 0,
              abs(frame.width * CGFloat(height) / frame.height - CGFloat(width)) <= 1 else {
            return XCTFail("Screen changed or app is not full screen")
        }

        // Do not let a default interruption handler dismiss an unrelated system dialog.
        addUIInterruptionMonitor(withDescription: "Stop on interruption") { _ in
            XCTFail("UI interrupted")
            return false
        }
        let point = app.coordinate(withNormalizedOffset: CGVector(
            dx: CGFloat(x) / CGFloat(width), dy: CGFloat(y) / CGFloat(height)
        ))
        guard app.state == .runningForeground, app.frame == frame else {
            return XCTFail("Foreground app or frame changed")
        }
        point.tap()
    }
}
