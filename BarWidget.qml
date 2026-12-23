import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root

  moduleName: "ubruckhaus.ai-agents-map"

  readonly property string togglePath: decodeURIComponent(Qt.resolvedUrl("ai-agents-map-toggle").toString().replace(/^file:\/\//, ""))
  readonly property string statusPath: {
    const cache = Quickshell.env("XDG_CACHE_HOME") || (Quickshell.env("HOME") + "/.cache")
    return cache + "/omarchy-ai-agents-map/bar-status.json"
  }
  property int activeCount: 0
  property int attentionCount: 0
  property string liveTooltip: "AI Agents Map"

  FileView {
    id: statusFile
    path: root.statusPath
    watchChanges: true
    onFileChanged: reload()
    onLoaded: {
      try {
        const raw = text()
        if (!raw || raw.length > 2048) {
          root.activeCount = 0
          root.attentionCount = 0
          root.liveTooltip = "AI Agents Map"
          return
        }
        const data = JSON.parse(raw)
        root.activeCount = Math.max(0, Math.min(99, Number(data.active) || 0))
        root.attentionCount = Math.max(0, Math.min(99, Number(data.attention) || 0))
        const tip = (typeof data.tooltip === "string" && data.tooltip.length > 0)
          ? data.tooltip.slice(0, 120) : "AI Agents Map"
        root.liveTooltip = tip
      } catch (e) {
        root.activeCount = 0
        root.attentionCount = 0
        root.liveTooltip = "AI Agents Map"
      }
    }
    onLoadFailed: {
      root.activeCount = 0
      root.attentionCount = 0
      root.liveTooltip = "AI Agents Map"
    }
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    // U+F06A9 (Material Design robot) from the Nerd Font.
    text: "\u{F06A9}"
    tooltipText: root.liveTooltip

    onPressed: function(mouseButton) {
      if (!root.bar || mouseButton !== Qt.LeftButton) return
      // Detached so a click is never dropped while a previous toggle is still running.
      Quickshell.execDetached([root.togglePath])
    }

    Rectangle {
      visible: root.attentionCount > 0 || root.activeCount > 0
      width: 6
      height: 6
      radius: 3
      anchors.top: parent.top
      anchors.right: parent.right
      anchors.topMargin: 4
      anchors.rightMargin: 4
      color: root.attentionCount > 0 ? Commons.Color.warning : Commons.Color.accent
    }
  }
}
