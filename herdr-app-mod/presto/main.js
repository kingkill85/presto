// Presto indicator for the Herdr desktop app's status bar.
//
// The app (herdr-core) runs no Herdr plugins, so this mod keeps the Presto
// poller alive instead: every 30 s it calls `poller_ctl.py ensure --source hc
// --json` in WSL (or natively on Linux/macOS), which starts the poller when it
// isn't running and reports whether it is and how the USB link to the Presto
// is doing. Two dots: poller, and Presto over USB. Click: check now.
//
// Props (in the layout): { "script": "/path/to/herdr-plugin/poller_ctl.py",
// "distro": "Ubuntu" } – distro only on Windows (WSL), "" for the default one.

import { View, div } from "gpui-kit";
import { h_flex } from "gpui-base";
import { exec, theme, window, checking, props } from "herdr";

const EVERY_MS = 30 * 1000;
const USB_FRESH_S = 90; // the poller sends every 5 s

export default class Presto extends View {
  init(_props, cx) {
    this.props = props() ?? {};
    this.state = null; // parsed status_json(), or { error }
    if (checking()) return;
    this.refresh(cx);
    cx.timer.every(EVERY_MS, (cx) => this.refresh(cx));
  }

  command() {
    const args = [this.props.script, "ensure", "--source", "hc", "--json"];
    if (window()?.platform !== "windows") return ["python3", args];
    const distro = this.props.distro ? ["-d", this.props.distro] : [];
    return ["wsl.exe", [...distro, "-e", "python3", ...args]];
  }

  refresh(cx) {
    if (!this.props.script) {
      this.state = { error: "set props.script in the layout" };
      return;
    }
    if (this.busy) return;
    this.busy = true;
    cx.spawn(async (cx) => {
      try {
        const [cmd, args] = this.command();
        const r = await exec(cmd, args, { timeout: 25000 });
        const line = r.stdout.trim().split("\n").pop();
        this.state = r.code === 0 && line ? JSON.parse(line) : { error: (r.stderr || r.stdout).trim().slice(-200) || `exit ${r.code}` };
      } catch (e) {
        this.state = { error: String(e?.message ?? e) };
      }
      this.busy = false;
      cx.notify();
    });
  }

  usb() {
    const u = this.state?.usb;
    const now = Date.now() / 1000;
    if (!this.state?.poller || !u) return ["off", "no data from the poller"];
    if (u.err === "not plugged in" || !u.port) return ["off", "not plugged in"];
    if (u.ok && now - u.ok < USB_FRESH_S) return ["ok", `connected on ${u.port}`];
    if (u.err === "busy") return ["warn", `${u.port} busy (mpremote, Thonny?)`];
    return ["warn", u.err ? `${u.port}: ${u.err}` : `${u.port}: nothing sent lately`];
  }

  render() {
    const t = theme();
    const color = { ok: t.ansi2, warn: t.working, bad: t.blocked, off: t.dim };
    const dot = (kind) => div().size(7).rounded(4).bg(color[kind]);
    const s = this.state;
    let poller, pollerTip;
    if (!s) [poller, pollerTip] = ["off", "checking…"];
    else if (s.error) [poller, pollerTip] = ["bad", `error: ${s.error}`];
    else if (s.poller) [poller, pollerTip] = ["ok", `poller running${s.pid ? ` (pid ${s.pid})` : ""}`];
    else [poller, pollerTip] = ["bad", s.stopped ? "poller stopped (poller_ctl.py start)" : "poller not running"];
    const [usb, usbTip] = this.usb();
    return h_flex().id("presto").size_full().px(10).gap(6).items_center().bg(t.chrome)
      .border_t(1).border_color(t.border).text_size(11.8).text_color(t.muted)
      .tooltip(`Presto · ${pollerTip} · USB: ${usbTip} (click to check)`)
      .on_click((_e, cx) => { this.refresh(cx); cx.notify(); })
      .child(div().text_color(t.foreground).child("Presto"))
      .child(dot(poller))
      .child(div().text_color(t.dim).child("USB"))
      .child(dot(usb));
  }
}
