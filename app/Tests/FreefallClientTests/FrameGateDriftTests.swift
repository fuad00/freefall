import Testing
@testable import FreefallClient

struct FrameGateDriftTests {
    @Test func reportsGradualChangesAgainstTheLastChangedFrame() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        let changedCell = 10 * FrameGate.cols + 9
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])

        grid[changedCell] = 84
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        grid[changedCell] = 88
        #expect(gate.feed(grid, width: 1280, height: 800) == [45, 50, 5, 5])
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
    }

    @Test func reportsEachChangedCellBesidesTheBoundingRect() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        _ = gate.feed(grid, width: 1280, height: 800)
        grid[0] = 200  // top-left corner
        grid[(FrameGate.rows - 1) * FrameGate.cols + FrameGate.cols - 1] = 200  // bottom-right corner
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])
        #expect(gate.lastRegions == [[0, 0, 40, 40], [1240, 760, 40, 40]])
        gate.reset()
        #expect(gate.lastRegions.isEmpty)
    }
}
