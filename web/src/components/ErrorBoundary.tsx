import { Component, type ReactNode } from 'react'

/**
 * Contains a render crash so it can't blank the whole app (the tab strip lives
 * OUTSIDE this boundary, so ⌘L / Esc keep working to recover). Remounts clean
 * when `resetKey` changes — e.g. toggling out of split view.
 */
export class ErrorBoundary extends Component<
  { children: ReactNode; resetKey?: unknown },
  { error: Error | null }
> {
  state = { error: null as Error | null }

  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  componentDidUpdate(prev: { resetKey?: unknown }) {
    if (prev.resetKey !== this.props.resetKey && this.state.error) {
      this.setState({ error: null })
    }
  }

  render() {
    if (this.state.error) {
      return (
        <div className="flex min-h-app flex-col items-center justify-center gap-2 px-6 text-center">
          <p className="text-[15px] font-medium text-ink">Something glitched in this view.</p>
          <p className="max-w-[24rem] text-[13px] text-ink-soft">
            Press ⌘L to leave split view, or reload the app.
          </p>
        </div>
      )
    }
    return this.props.children
  }
}
