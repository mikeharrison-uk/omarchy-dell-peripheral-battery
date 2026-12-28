import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Keyboard + mouse battery for the Dell Secure Link receiver. One reader run
// per interval feeds both indicators; dell_peripheral_battery.py serialises and caches
// receiver access, so extra bar instances do not cause extra HID queries.
// A child `--watch` process reports device activity for instant updates.
BarWidget {
  id: root
  moduleName: "io.github.mikeharrison-uk.dell-peripheral-battery"

  readonly property string reader: Qt.resolvedUrl("dell_peripheral_battery.py").toString().replace(/^file:\/\//, "")
  readonly property color warningColor: String(setting("warningColor", "#e5a50a"))
  readonly property color criticalColor: setting("criticalColor", "") !== ""
    ? String(setting("criticalColor", "")) : (bar ? bar.urgent : Commons.Color.urgent)

  // Shown until the first reading arrives, or if the reader fails outright.
  function placeholder(name, icon, reason) {
    return { text: String.fromCodePoint(icon) + " --", status: "unavailable", level: "unavailable",
             tooltip: name + "\nCharge: unknown\nStatus: " + reason }
  }

  function placeholders(reason) {
    return [placeholder("Dell Pro 7 KM746 Keyboard", 0xf0310, reason),
            placeholder("Dell Pro 7 KM746 Mouse", 0xf037e, reason)]
  }

  property var devices: placeholders("Waiting for first reading")
  property string receiverStatus: ""

  property bool pendingRefresh: false

  function refresh(force) {
    if (proc.running) {
      pendingRefresh = true
      return
    }
    proc.force = force === true
    proc.running = true
  }

  function update(raw) {
    var data
    try { data = JSON.parse(raw) } catch (e) { data = null }
    if (!data || !Array.isArray(data.devices)) {
      devices = placeholders("Battery reader failed (run dell_peripheral_battery.py --plain)")
      return
    }
    receiverStatus = data.receiver ? String(data.receiver.status || "") : ""
    devices = data.devices
  }

  function colorFor(device) {
    if (device.level === "critical") return root.criticalColor
    if (device.level === "warning") return root.warningColor
    return bar ? bar.barForeground : Commons.Color.foreground
  }

  visible: !(setting("hideWhenMissing", false) === true && receiverStatus === "missing")
  implicitWidth: row.implicitWidth
  implicitHeight: barSize

  IpcHandler {
    target: "io.github.mikeharrison-uk.dell-peripheral-battery"

    function refresh(): void {
      root.broadcast("refresh")
    }
  }

  Process {
    id: proc
    property bool force: false
    // `timeout` is a backstop only; the reader has its own deadline.
    command: ["timeout", "-k", "3", "20", "python3", "-I", root.reader, "--json"].concat(force ? ["--force"] : [])
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.update(text)
    }
    onExited: if (root.pendingRefresh) {
      root.pendingRefresh = false
      Qt.callLater(root.refresh, false)
    }
  }

  // Read-only activity listener: the receiver answers battery queries from
  // cache even for a switched-off device, so freshness comes from activity.
  Process {
    id: watcher
    command: ["python3", "-I", root.reader, "--watch"]
    stdout: SplitParser {
      onRead: root.refresh(false)
    }
    onExited: watcherRestart.start()
  }

  // Started here, not with `running: true`, so `command` is bound first.
  Component.onCompleted: watcher.running = true

  Timer {
    id: watcherRestart
    interval: 15000
    onTriggered: if (!watcher.running) watcher.running = true
  }

  Timer {
    interval: Math.max(10, Number(root.setting("interval", 60))) * 1000
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.refresh(false)
  }

  Row {
    id: row
    height: parent.height
    spacing: 0

    Repeater {
      model: root.devices

      WidgetButton {
        required property var modelData
        bar: root.bar
        text: modelData.text || ""
        tooltipText: modelData.tooltip || ""
        foreground: root.colorFor(modelData)
        dimmed: modelData.status !== "ok"
        horizontalMargin: 5
        fontSize: Style.font.body
        onPressed: root.refresh(true)
      }
    }
  }
}
