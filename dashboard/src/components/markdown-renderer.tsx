import {
  memo,
  useEffect,
  useState,
  type ComponentProps,
  type ComponentPropsWithoutRef,
} from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import rehypeRaw from 'rehype-raw'
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'

interface MarkdownRendererProps {
  content: string
  className?: string
  untrusted?: boolean
}

type MarkdownComponentProps<T extends 'code' | 'pre'> = ComponentPropsWithoutRef<T> & {
  node?: unknown
}

type MarkdownPlugin = NonNullable<ComponentProps<typeof ReactMarkdown>['remarkPlugins']>[number]

interface MathPluginSet {
  remark: MarkdownPlugin[]
  rehype: MarkdownPlugin[]
  rehypeUntrusted: MarkdownPlugin[]
}

const SANITIZE_SCHEMA: typeof defaultSchema = {
  ...defaultSchema,
  strip: Array.from(
    new Set([
      ...(defaultSchema.strip ?? ['script']),
      'script',
      'style',
      'iframe',
      'object',
      'embed',
      'noscript',
      'template',
    ])
  ),
  attributes: {
    ...defaultSchema.attributes,
    code: [['className', /^language-./, 'math-inline', 'math-display']],
  },
  protocols: {
    ...defaultSchema.protocols,
    href: ['http', 'https', 'mailto'],
    src: ['http', 'https'],
  },
}

const REMARK_PLUGINS: MarkdownPlugin[] = [remarkGfm]
const REHYPE_PLUGINS: MarkdownPlugin[] = [rehypeRaw, [rehypeSanitize, SANITIZE_SCHEMA]]
const REHYPE_PLUGINS_UNTRUSTED: MarkdownPlugin[] = []

const MARKDOWN_COMPONENTS: Components = {
  // 自定义代码样式：块级样式交给 pre，避免行内反引号被渲染成独立代码块。
  code({ className, children, node, ...props }: MarkdownComponentProps<'code'>) {
    void node

    return (
      <code
        className={`${className ?? ''} bg-muted rounded px-1.5 py-0.5 font-mono text-sm`}
        {...props}
      >
        {children}
      </code>
    )
  },
  pre({ children, node, ...props }: MarkdownComponentProps<'pre'>) {
    void node

    return (
      <pre
        className="bg-muted my-3 overflow-x-auto rounded-lg p-4 text-sm [&>code]:block [&>code]:bg-transparent [&>code]:p-0"
        {...props}
      >
        {children}
      </pre>
    )
  },
  // 自定义表格样式
  table({ children, ...props }) {
    return (
      <div className="overflow-x-auto">
        <table className="border-border border-collapse border" {...props}>
          {children}
        </table>
      </div>
    )
  },
  th({ children, ...props }) {
    return (
      <th className="border-border bg-muted border px-4 py-2 text-left font-semibold" {...props}>
        {children}
      </th>
    )
  },
  td({ children, ...props }) {
    return (
      <td className="border-border border px-4 py-2" {...props}>
        {children}
      </td>
    )
  },
  // 自定义链接样式
  a({ children, node, className, target, rel, ...props }) {
    void node
    void className
    void target
    void rel

    return (
      <a
        {...props}
        className="text-primary hover:underline"
        target="_blank"
        rel="noopener noreferrer"
      >
        {children}
      </a>
    )
  },
  // 图片默认剥离 Referrer，避免第三方图床泄露 WebUI 来源地址。
  img({ node, alt, referrerPolicy, ...props }) {
    void node
    void referrerPolicy

    return <img {...props} alt={alt ?? ''} referrerPolicy="no-referrer" />
  },
  // 自定义引用块样式
  blockquote({ children, ...props }) {
    return (
      <blockquote
        className="border-primary text-muted-foreground border-l-4 pl-4 italic"
        {...props}
      >
        {children}
      </blockquote>
    )
  },
  // 自定义标题样式
  h1({ children, ...props }) {
    return (
      <h1 className="mt-6 mb-4 text-3xl font-bold" {...props}>
        {children}
      </h1>
    )
  },
  h2({ children, ...props }) {
    return (
      <h2 className="mt-5 mb-3 text-2xl font-bold" {...props}>
        {children}
      </h2>
    )
  },
  h3({ children, ...props }) {
    return (
      <h3 className="mt-4 mb-2 text-xl font-bold" {...props}>
        {children}
      </h3>
    )
  },
  h4({ children, ...props }) {
    return (
      <h4 className="mt-3 mb-2 text-lg font-semibold" {...props}>
        {children}
      </h4>
    )
  },
  // 自定义列表样式
  ul({ children, ...props }) {
    return (
      <ul className="my-2 list-inside list-disc space-y-1" {...props}>
        {children}
      </ul>
    )
  },
  ol({ children, ...props }) {
    return (
      <ol className="my-2 list-inside list-decimal space-y-1" {...props}>
        {children}
      </ol>
    )
  },
  // 自定义段落样式
  p({ children, ...props }) {
    return (
      <p className="my-2 leading-relaxed" {...props}>
        {children}
      </p>
    )
  },
  // 自定义分隔线样式
  hr({ ...props }) {
    return <hr className="border-border my-4" {...props} />
  },
}

let mathPluginSet: MathPluginSet | null = null
let mathPluginSetPromise: Promise<MathPluginSet> | null = null

function contentHasMath(content: string): boolean {
  return content.includes('$') || content.includes('\\(') || content.includes('\\[')
}

function loadMathPluginSet(): Promise<MathPluginSet> {
  if (mathPluginSet) return Promise.resolve(mathPluginSet)
  mathPluginSetPromise ??= Promise.all([
    import('remark-math'),
    import('rehype-katex'),
    import('katex/dist/katex.min.css'),
  ])
    .then(([remarkMathModule, rehypeKatexModule]) => {
      mathPluginSet = {
        remark: [remarkGfm, remarkMathModule.default],
        rehype: [rehypeRaw, [rehypeSanitize, SANITIZE_SCHEMA], rehypeKatexModule.default],
        rehypeUntrusted: [rehypeKatexModule.default],
      }
      return mathPluginSet
    })
    .catch((err) => {
      mathPluginSetPromise = null
      throw err
    })
  return mathPluginSetPromise
}

type MarkdownPluginProps = ComponentProps<typeof ReactMarkdown>

function MarkdownRendererComponent({
  content,
  className = '',
  untrusted = false,
}: MarkdownRendererProps) {
  const needsMath = contentHasMath(content)
  const [mathPlugins, setMathPlugins] = useState<MathPluginSet | null>(() =>
    needsMath ? mathPluginSet : null
  )
  const [mathError, setMathError] = useState<Error | null>(null)

  useEffect(() => {
    if (!needsMath || mathPlugins) return
    let cancelled = false
    void loadMathPluginSet().then(
      (plugins) => {
        if (!cancelled) setMathPlugins(plugins)
      },
      (error: unknown) => {
        if (!cancelled) {
          setMathError(error instanceof Error ? error : new Error('KaTeX 加载失败'))
        }
      }
    )
    return () => {
      cancelled = true
    }
  }, [mathPlugins, needsMath])

  if (mathError) throw mathError

  const activeMath = needsMath ? mathPlugins : null
  const remarkPlugins = activeMath?.remark ?? REMARK_PLUGINS
  const rehypePlugins: MarkdownPluginProps['rehypePlugins'] = untrusted
    ? (activeMath?.rehypeUntrusted ?? REHYPE_PLUGINS_UNTRUSTED)
    : (activeMath?.rehype ?? REHYPE_PLUGINS)

  return (
    <div className={`prose prose-sm dark:prose-invert max-w-none ${className}`}>
      <ReactMarkdown
        remarkPlugins={remarkPlugins}
        rehypePlugins={rehypePlugins}
        skipHtml={untrusted}
        disallowedElements={untrusted ? ['img'] : undefined}
        components={MARKDOWN_COMPONENTS}
      >
        {content}
      </ReactMarkdown>
    </div>
  )
}

export const MarkdownRenderer = memo(MarkdownRendererComponent)
