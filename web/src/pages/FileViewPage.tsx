import { useEffect, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { ArrowSquareOut, CaretLeft, DownloadSimple, FileText } from '@phosphor-icons/react'

import { TopBar, TOP_BAR_LEAD_LINK } from '../components/TopBar'
import { safeViewSrc } from '../lib/linkTarget'
import { attachmentDownloadHref } from '../lib/attachmentUrl'
import { useTabs } from '../lib/tabs'
import { assistantName } from '../lib/brand'
import { useImageFailure } from '../components/AttachmentImage'

const IMAGE = /\.(png|jpe?g|gif|webp|svg|avif|bmp)$/i
const VIDEO = /\.(mp4|webm|mov|m4v)$/i
const AUDIO = /\.(mp3|m4a|wav|ogg|aac)$/i

function fileName(src: string): string {
  const path = src.split(/[?#]/)[0]
  try {
    return decodeURIComponent(path.split('/').pop() || 'File')
  } catch {
    return path.split('/').pop() || 'File'
  }
}

/**
 * A Neo file (task attachment, export) opened in its own Neo tab from a
 * long-pressed link. Only this origin's /api/ files (safeViewSrc).
 *
 * Images, video and audio render inline. Other files (PDF, docx, ...) cannot
 * be framed — every /api/ response carries frame-ancestors 'none' — so they
 * get an Open / Download panel rather than a blank, blocked frame.
 */
export function FileViewPage() {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const { setActiveTitle } = useTabs()
  const src = safeViewSrc(params.get('src'))
  const name = src ? fileName(src) : 'File'
  const [mediaBroken, setBroken] = useState(false)
  // An image that cannot load (or already failed before this page mounted)
  // falls back to the file card, which names it as unavailable.
  const img = useImageFailure(src ?? undefined)
  const broken = mediaBroken || img.failed

  useEffect(() => {
    setActiveTitle(name)
    document.title = `${name} · ${assistantName()}`
  }, [name, setActiveTitle])

  const path = src ? src.split(/[?#]/)[0] : ''
  const kind = !src || broken ? 'other' : IMAGE.test(path) ? 'image' : VIDEO.test(path) ? 'video' : AUDIO.test(path) ? 'audio' : 'other'

  return (
    <main className="flex min-h-app flex-col bg-canvas text-ink">
      <TopBar
        title={name}
        lead={
          <button
            type="button"
            onClick={() => (window.history.length > 1 ? navigate(-1) : navigate('/'))}
            className={TOP_BAR_LEAD_LINK}
            aria-label="Back"
          >
            <CaretLeft size={17} />
          </button>
        }
        actions={
          src ? (
            <>
              {/* Download from the header for EVERY kind, not only files the
                  page can't render (a viewed image had no way out). */}
              <a href={attachmentDownloadHref(src) ?? src} download={name} className={TOP_BAR_LEAD_LINK}
                aria-label={`Download ${name}`} title="Download" data-testid="file-view-download">
                <DownloadSimple size={16} />
              </a>
              <a href={src} target="_blank" rel="noopener noreferrer" className={TOP_BAR_LEAD_LINK}
                aria-label="Open in browser tab" title="Open in browser tab">
                <ArrowSquareOut size={16} />
              </a>
            </>
          ) : undefined
        }
      />
      <div className="flex flex-1 items-center justify-center p-4">
        {!src ? (
          <p className="text-sm text-ink-muted">This link isn't a Neo file, so it can't open here.</p>
        ) : kind === 'image' ? (
          <img ref={img.ref} src={src} alt={name} onError={img.markFailed} onLoad={img.markLoaded}
            className="max-h-[calc(100dvh-8rem)] max-w-full rounded-card object-contain shadow-soft" />
        ) : kind === 'video' ? (
          <video src={src} controls onError={() => setBroken(true)} className="max-h-[calc(100dvh-8rem)] max-w-full rounded-card" />
        ) : kind === 'audio' ? (
          <audio src={src} controls onError={() => setBroken(true)} className="w-full max-w-md" />
        ) : (
          <div className="flex w-full max-w-sm flex-col items-center gap-3 rounded-card border border-line bg-paper p-6 text-center">
            <FileText size={36} weight="duotone" className="text-ink-soft" />
            <p className="break-all text-[15px] font-medium">{name}</p>
            {img.failed && IMAGE.test(path) && (
              <p data-testid="file-view-image-unavailable" className="text-sm italic text-ink-muted">
                Image unavailable: {name}
              </p>
            )}
            <div className="flex gap-2">
              <a href={src} target="_blank" rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 rounded-full bg-ink px-4 py-2 text-[13px] font-medium text-canvas">
                <ArrowSquareOut size={14} /> Open
              </a>
              <a href={attachmentDownloadHref(src) ?? src} download={name}
                className="inline-flex items-center gap-1.5 rounded-full border border-line px-4 py-2 text-[13px] font-medium text-ink">
                <DownloadSimple size={14} /> Download
              </a>
            </div>
          </div>
        )}
      </div>
    </main>
  )
}
