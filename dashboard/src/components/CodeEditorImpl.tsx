import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { Extension, Range, RangeSet } from '@codemirror/state'
import { oneDark } from '@codemirror/theme-one-dark'
import { Decoration, EditorView, keymap, ViewPlugin } from '@codemirror/view'
import CodeMirror from '@uiw/react-codemirror'

import { useTheme } from '@/components/use-theme'

import type { CodeEditorProps, CodeEditorRangeClassName, Language } from './CodeEditor'

const EMPTY_LINE_CLASS_NAMES: Record<number, string> = {}
const EMPTY_RANGE_CLASS_NAMES: CodeEditorRangeClassName[] = []
const EMPTY_EXTENSIONS: Extension[] = []
const placeholderListeners = new Map<string, CodeEditorProps['onPlaceholderClick']>()

const BASIC_SETUP_WITH_ACTIVE_LINE = {
  lineNumbers: true,
  highlightActiveLineGutter: true,
  highlightSpecialChars: true,
  history: true,
  foldGutter: true,
  drawSelection: true,
  dropCursor: true,
  allowMultipleSelections: true,
  indentOnInput: true,
  syntaxHighlighting: true,
  bracketMatching: true,
  closeBrackets: true,
  autocompletion: true,
  rectangularSelection: true,
  crosshairCursor: true,
  highlightActiveLine: true,
  highlightSelectionMatches: true,
  closeBracketsKeymap: true,
  defaultKeymap: true,
  searchKeymap: true,
  historyKeymap: true,
  foldKeymap: true,
  completionKeymap: true,
  lintKeymap: true,
}

const BASIC_SETUP_WITHOUT_ACTIVE_LINE = {
  ...BASIC_SETUP_WITH_ACTIVE_LINE,
  highlightActiveLineGutter: false,
  highlightActiveLine: false,
}

const editorChromeTheme = EditorView.theme({
  '&': {
    fontFamily: '"JetBrains Mono", "Fira Code", "Consolas", "Monaco", monospace',
    minHeight: 0,
  },
  '.cm-content': {
    fontFamily: '"JetBrains Mono", "Fira Code", "Consolas", "Monaco", monospace',
  },
  '.cm-gutters': {
    fontFamily: '"JetBrains Mono", "Fira Code", "Consolas", "Monaco", monospace',
  },
  '.cm-scroller': {
    fontFamily: '"JetBrains Mono", "Fira Code", "Consolas", "Monaco", monospace',
    minHeight: 0,
    overflow: 'auto !important',
    overscrollBehavior: 'contain',
    touchAction: 'pan-x pan-y',
  },
  '.cm-prompt-diff-added': {
    backgroundColor: 'rgba(34, 197, 94, 0.18)',
    boxShadow: 'inset 4px 0 0 rgb(34, 197, 94)',
  },
  '.cm-prompt-diff-removed': {
    backgroundColor: 'rgba(239, 68, 68, 0.18)',
    boxShadow: 'inset 4px 0 0 rgb(239, 68, 68)',
  },
  '.cm-prompt-diff-added-text': {
    backgroundColor: 'rgba(34, 197, 94, 0.38)',
    borderRadius: '2px',
    color: 'rgb(20, 83, 45)',
  },
  '.cm-prompt-diff-removed-text': {
    backgroundColor: 'rgba(239, 68, 68, 0.34)',
    borderRadius: '2px',
    color: 'rgb(127, 29, 29)',
  },
})

const placeholderMarkTheme = EditorView.theme({
  '.cm-prompt-placeholder': {
    backgroundColor: 'hsl(var(--primary) / 0.1)',
    borderRadius: '3px',
  },
  '.cm-prompt-placeholder:hover': {
    backgroundColor: 'hsl(var(--primary) / 0.2)',
    cursor: 'pointer',
  },
})

const dashboardCodeScrollerMarker = ViewPlugin.fromClass(
  class {
    constructor(view: EditorView) {
      // 标记 CodeMirror 的真实 scrollDOM，避免依赖它内部 class 的注入顺序。
      view.scrollDOM.dataset.dashboardCodeScroller = 'true'
    }
  }
)

const languageExtensionCache = new Map<Language, Extension[]>()

const languageLoaders: Record<Exclude<Language, 'text'>, () => Promise<Extension[]>> = {
  python: async () => {
    const { python } = await import('@codemirror/lang-python')
    return [python()]
  },
  json: async () => {
    const [{ json, jsonParseLinter }, { linter }] = await Promise.all([
      import('@codemirror/lang-json'),
      import('@codemirror/lint'),
    ])
    return [json(), linter(jsonParseLinter())]
  },
  toml: async () => {
    const [{ StreamLanguage }, { toml }] = await Promise.all([
      import('@codemirror/language'),
      import('@codemirror/legacy-modes/mode/toml'),
    ])
    return [StreamLanguage.define(toml)]
  },
  css: async () => {
    const { css } = await import('@codemirror/lang-css')
    return [css()]
  },
}

function useLanguageExtensions(language: Language): Extension[] {
  const [loadedLanguage, setLoadedLanguage] = useState(language)
  const [extensions, setExtensions] = useState<Extension[]>(
    () => languageExtensionCache.get(language) ?? EMPTY_EXTENSIONS
  )

  if (loadedLanguage !== language) {
    setLoadedLanguage(language)
    setExtensions(languageExtensionCache.get(language) ?? EMPTY_EXTENSIONS)
  }

  useEffect(() => {
    if (language === 'text' || languageExtensionCache.has(language)) return
    let cancelled = false
    void languageLoaders[language]().then((loaded) => {
      languageExtensionCache.set(language, loaded)
      if (!cancelled) setExtensions(loaded)
    })
    return () => {
      cancelled = true
    }
  }, [language])

  return extensions
}

function createDiffDecorationExtension(
  lineClassNames: Record<number, string>,
  rangeClassNames: CodeEditorRangeClassName[]
) {
  return EditorView.decorations.compute([], (state) => {
    const lineDecorations = Object.entries(lineClassNames)
      .map(([lineNumber, className]) => {
        const parsedLineNumber = Number(lineNumber)
        if (
          !Number.isInteger(parsedLineNumber) ||
          parsedLineNumber < 1 ||
          parsedLineNumber > state.doc.lines
        ) {
          return null
        }
        return Decoration.line({ class: className }).range(state.doc.line(parsedLineNumber).from)
      })
      .filter((decoration): decoration is Range<Decoration> => decoration !== null)

    const rangeDecorations = rangeClassNames
      .map((range) => {
        if (
          range.fromLine < 1 ||
          range.toLine < 1 ||
          range.fromLine > state.doc.lines ||
          range.toLine > state.doc.lines ||
          range.fromLine > range.toLine
        ) {
          return null
        }

        const fromLine = state.doc.line(range.fromLine)
        const toLine = state.doc.line(range.toLine)
        const fromCh = Math.max(0, Math.min(range.fromCh, fromLine.length))
        const toCh = Math.max(0, Math.min(range.toCh, toLine.length))
        const from = fromLine.from + fromCh
        const to = toLine.from + toCh
        if (to <= from) {
          return null
        }
        return Decoration.mark({ class: range.className }).range(from, to)
      })
      .filter((decoration): decoration is Range<Decoration> => decoration !== null)

    return Decoration.set([...lineDecorations, ...rangeDecorations], true) as RangeSet<Decoration>
  })
}

function inspectPlaceholder(
  view: EditorView,
  position: number,
  x: number,
  y: number,
  onPlaceholderClick: CodeEditorProps['onPlaceholderClick']
) {
  if (!onPlaceholderClick) return false
  const line = view.state.doc.lineAt(position)
  for (const match of line.text.matchAll(/(?<!\{)\{([A-Za-z_]\w*)\}(?!\})/g)) {
    const start = line.from + match.index!
    if (position >= start && position <= start + match[0].length) {
      onPlaceholderClick({ name: match[1], x, y })
      return true
    }
  }
  return false
}

export default function CodeEditorImpl({
  value,
  onChange,
  language = 'text',
  readOnly = false,
  highlightActiveLine = true,
  height = '400px',
  minHeight,
  maxHeight,
  placeholder,
  theme,
  className = '',
  lineClassNames = EMPTY_LINE_CLASS_NAMES,
  rangeClassNames = EMPTY_RANGE_CLASS_NAMES,
  onPlaceholderClick,
}: CodeEditorProps) {
  const { resolvedTheme } = useTheme()
  const listenerId = useId()
  const onChangeRef = useRef(onChange)
  const onPlaceholderClickRef = useRef(onPlaceholderClick)
  useLayoutEffect(() => {
    onChangeRef.current = onChange
    onPlaceholderClickRef.current = onPlaceholderClick
    placeholderListeners.set(listenerId, onPlaceholderClick)
    return () => {
      placeholderListeners.delete(listenerId)
    }
  }, [listenerId, onChange, onPlaceholderClick])

  const languageExtensions = useLanguageExtensions(language)
  const placeholderClickEnabled = onPlaceholderClick !== undefined
  const placeholderExtensions = useMemo(() => {
    if (!placeholderClickEnabled) return EMPTY_EXTENSIONS
    return [
      EditorView.domEventHandlers({
        click(event, view) {
          const position = view.posAtCoords({ x: event.clientX, y: event.clientY })
          return (
            position !== null &&
            inspectPlaceholder(
              view,
              position,
              event.clientX,
              event.clientY,
              placeholderListeners.get(listenerId)
            )
          )
        },
      }),
      keymap.of([
        {
          key: 'Alt-Enter',
          run(view) {
            const position = view.state.selection.main.head
            const coords = view.coordsAtPos(position)
            return coords
              ? inspectPlaceholder(
                  view,
                  position,
                  coords.left,
                  coords.bottom,
                  placeholderListeners.get(listenerId)
                )
              : false
          },
        },
      ]),
      EditorView.decorations.compute(['doc'], (state) => {
        const ranges: Range<Decoration>[] = []
        for (const match of state.doc.toString().matchAll(/(?<!\{)\{([A-Za-z_]\w*)\}(?!\})/g)) {
          ranges.push(
            Decoration.mark({ class: 'cm-prompt-placeholder' }).range(
              match.index!,
              match.index! + match[0].length
            )
          )
        }
        return Decoration.set(ranges)
      }),
      placeholderMarkTheme,
    ]
  }, [listenerId, placeholderClickEnabled])
  const basicSetup = highlightActiveLine
    ? BASIC_SETUP_WITH_ACTIVE_LINE
    : BASIC_SETUP_WITHOUT_ACTIVE_LINE

  const extensions = useMemo(() => {
    const next: Extension[] = [
      ...languageExtensions,
      EditorView.lineWrapping,
      editorChromeTheme,
      dashboardCodeScrollerMarker,
      createDiffDecorationExtension(lineClassNames, rangeClassNames),
    ]
    if (readOnly) {
      next.push(EditorView.editable.of(false))
    }
    if (placeholderExtensions.length > 0) {
      next.push(...placeholderExtensions)
    }
    return next
  }, [languageExtensions, lineClassNames, placeholderExtensions, rangeClassNames, readOnly])

  const handleChange = useCallback((nextValue: string) => {
    onChangeRef.current?.(nextValue)
  }, [])

  // 如果外部传了 theme prop 则使用，否则从 context 自动获取
  const effectiveTheme = theme ?? resolvedTheme

  return (
    <div
      data-dashboard-code-editor="true"
      className={`custom-scrollbar min-h-0 overflow-hidden rounded-md border ${className}`}
    >
      <CodeMirror
        className="min-h-0"
        value={value}
        height={height}
        minHeight={minHeight}
        maxHeight={maxHeight}
        style={{ height, minHeight, maxHeight }}
        theme={effectiveTheme === 'dark' ? oneDark : undefined}
        extensions={extensions}
        onChange={handleChange}
        placeholder={placeholder}
        basicSetup={basicSetup}
      />
    </div>
  )
}
