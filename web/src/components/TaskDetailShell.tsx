import { useEffect, useRef, useState } from 'react'
import { useParams } from 'react-router-dom'
import { useBrowserPane } from '../lib/browserPane'
import { TaskListPage } from '../pages/TaskListPage'
import { TaskChatPage } from '../pages/TaskChatPage'

/**
 * Master–detail shell for wide screens: on tablets-
 * landscape and desktop, a task drill-down keeps the task list as a left
 * lane ("task drawer") with the conversation in the right lane — and the
 * drawer collapses to give the drill-down the full width. Phones (and ⌘L
 * split panes, which are already narrow) keep the single-view behavior.
 *
 * Both lanes are plain route components: the lane list highlights the open
 * task via useParams, and clicking a row navigates normally — the shell
 * persists, only the right lane swaps.
 */

const IS_EMBED =
  typeof window !== 'undefined' &&
  new URLSearchParams(window.location.search).has('embed')

const LANE_KEY = 'echo-lane-open'

function useWide(): boolean {
  const [wide, setWide] = useState(
    () => typeof window !== 'undefined' && window.matchMedia('(min-width: 1024px)').matches,
  )
  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)')
    const on = () => setWide(mq.matches)
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [])
  return wide
}

export function TaskDetailShell() {
  const { taskNumber } = useParams()
  const wide = useWide()
  const [laneOpen, setLaneOpen] = useState(() => {
    try {
      return localStorage.getItem(LANE_KEY) !== '0'
    } catch {
      return true
    }
  })
  // The browser pane needs the room (Avery, iPad landscape: lane
  // 24rem + pane 44rem left the conversation a ~120px sliver). Opening the
  // pane on anything narrower than all three lanes comfortably fit hides the
  // lane for as long as the pane is open; it comes back when the pane closes.
  // A tap on the header toggle overrides it either way. Not persisted: the
  // remembered preference (LANE_KEY) is only ever the user's own choice.
  const pane = useBrowserPane()
  const browsing = pane != null && pane.task === Number(taskNumber)
  const [autoHidden, setAutoHidden] = useState(false)
  const wasBrowsing = useRef(false)
  useEffect(() => {
    if (browsing && !wasBrowsing.current) {
      setAutoHidden(window.innerWidth < 1600)
    } else if (!browsing && wasBrowsing.current) {
      setAutoHidden(false)
    }
    wasBrowsing.current = browsing
  }, [browsing])
  const laneShown = laneOpen && !autoHidden
  const toggleLane = () => {
    if (autoHidden) {
      setAutoHidden(false)
      if (!laneOpen) persistLane(true)
      return
    }
    persistLane(!laneOpen)
  }
  const persistLane = (open: boolean) => {
    try {
      localStorage.setItem(LANE_KEY, open ? '1' : '0')
    } catch {
      /* private mode */
    }
    setLaneOpen(open)
  }

  // Phones + embedded split panes get the single-view drill-down. That is now
  // purely a CSS difference and NOT a different element tree: `display:
  // contents` erases these two wrappers from layout while keeping TaskChatPage
  // at a FIXED position in the React tree.
  //
  // It used to be two branches (a bare <TaskChatPage/> vs one nested two divs
  // deep). React reconciles by position, so rotating an iPad across the 1024px
  // breakpoint moved TaskChatPage between those branches and React unmounted
  // it and mounted a fresh one. That threw away everything the page held in
  // memory — including an in-progress voice recording, whose unmount teardown
  // stops the mic and discards the captured chunks ("when I
  // click the voice transcription option and then I change orientation, it
  // resets and loses all the data"). Typed text survived only because the
  // composer write-throughs it to localStorage; audio has nowhere to go.
  //
  // Keep the wrappers unconditional. The `split && …` children render `false`
  // when narrow, which still holds their slot in the children array, so
  // TaskChatPage's position never shifts.
  const split = wide && !IS_EMBED

  return (
    <div className={split ? 'isolate relative flex h-screen overflow-hidden' : 'contents'}>
      {/* ONE backdrop behind both lanes (Avery: "the two bgs looks
          bad on tasks list expanded desktop view, should be one bg"). Each lane
          used to paint its own topo + glows, so the topo lines broke at the
          divider and the glows sat in two different places. In split view the
          shell owns the backdrop and both lanes are see-through. */}
      {split && (
        <div aria-hidden data-shared-backdrop="" className="pointer-events-none absolute inset-0 -z-10">
          <div className="ocean-topo absolute inset-0" />
          <div className="apps-aurora aurora-soft absolute inset-0 overflow-hidden">
            <span /><span /><span />
          </div>
        </div>
      )}
      {split && laneShown && (
        <aside className="w-[24rem] shrink-0 overflow-y-auto border-r border-line/40">
          <TaskListPage inLane />
        </aside>
      )}
      <div className={split ? 'relative min-w-0 flex-1 overflow-y-auto' : 'contents'}>
        {/* The lane toggle lives in the thread header (its left caret), not a
            floating button: on an iPad the floating one sat on top of the
            composer's first button and read as part of the composer. */}
        <TaskChatPage
          key={taskNumber}
          sharedBackdrop={split}
          lane={split ? { open: laneShown, toggle: toggleLane } : undefined}
        />
      </div>
    </div>
  )
}
