/// Whether the frames can show an app that `open` just ran on: its windows
/// may sit behind other apps' windows (Background opens without bringing it
/// forward) or on a display other than the captured one. The brain tells
/// the planner, so it does not repeat `open` and a shortcut waiting for a
/// window that will never appear in the frame (#1051).
public enum WindowView: String, Equatable, Sendable {
    case shown
    case covered  // on the captured display, but mostly behind other windows
    case otherDisplay = "other_display"  // no window of the app on the captured display
    case offScreen = "off_screen"  // windows, none on screen: minimized, hidden or on another Space

    /// Windows smaller than this (points) do not count: status items, badges.
    static let minSide = 100.0
    /// A window shows when at least this share of it is in front of others.
    static let shownShare = 0.25
    static let grid = 16

    /// `stack`: every on-screen window, front to back, marked when the app
    /// owns it. `area`: the captured display or region, Quartz global points.
    /// `offScreen`: the app's windows that are not on screen (another Space,
    /// minimized, the app hidden), normal windows only. Nil when the app has no window
    /// of a useful size at all (still launching, or windowless): nothing to tell.
    public static func of(stack: [StackedWindow], offScreen: [StackedWindow] = [],
                          area: (x: Double, y: Double, w: Double, h: Double)) -> WindowView? {
        let useful = { (w: StackedWindow) in w.w >= minSide && w.h >= minSide }
        let own = stack.filter { $0.isTarget && useful($0) }
        guard !own.isEmpty else { return offScreen.contains(where: useful) ? .offScreen : nil }
        var onArea = false
        var best = 0.0
        for win in own {
            let x0 = max(win.x, area.x), x1 = min(win.x + win.w, area.x + area.w)
            let y0 = max(win.y, area.y), y1 = min(win.y + win.h, area.y + area.h)
            guard x1 - x0 >= 1, y1 - y0 >= 1 else { continue }
            onArea = true
            // Sample the window's part on the area; a point shows the app when
            // the frontmost window there is the app's own.
            var shown = 0
            for i in 0..<grid {
                for j in 0..<grid {
                    let px = x0 + (x1 - x0) * (Double(i) + 0.5) / Double(grid)
                    let py = y0 + (y1 - y0) * (Double(j) + 0.5) / Double(grid)
                    if stack.first(where: { $0.contains(px, py) })?.isTarget == true { shown += 1 }
                }
            }
            let share = Double(shown) / Double(grid * grid) * ((x1 - x0) * (y1 - y0)) / (win.w * win.h)
            best = max(best, share)
        }
        if !onArea { return .otherDisplay }
        return best >= shownShare ? .shown : .covered
    }
}
