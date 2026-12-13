"use client"

import { Component } from "react"

// Contains a render failure inside one workspace view. It sits below the component that
// owns the access token, so the workspace stays unlocked and the other views keep working.
export default class PanelBoundary extends Component {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  render() {
    if (!this.state.failed) return this.props.children
    return (
      <section className="panel view-failure" role="alert">
        <h2>{this.props.label} could not be displayed</h2>
        <p>Your workspace is still unlocked. Reload this view to try again; unsaved entries in it are cleared.</p>
        <button type="button" onClick={() => {
          // This button is about to unmount; park focus on the page's main region first.
          document.getElementById("main")?.focus()
          this.setState({ failed: false })
        }}>Reload this view</button>
      </section>
    )
  }
}
