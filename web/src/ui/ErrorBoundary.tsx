import { Component, type ReactNode } from "react";
import { translate } from "../i18n/core";

/** Last line of defence: a programming mistake shows a calm page with a way out, never a blank screen or a stack trace. */
export class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  componentDidCatch(error: unknown) {
    console.error("unhandled interface error", error);
  }
  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="screen-center">
        <div className="card narrow" role="alert">
          <h1>{translate("crash.title")}</h1>
          <p>{translate("crash.body")}</p>
          <button type="button" className="button primary" onClick={() => window.location.assign("/")}>{translate("crash.reload")}</button>
        </div>
      </div>
    );
  }
}
