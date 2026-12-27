import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'

const md = new MarkdownIt({ html: false, linkify: true, breaks: true })

// 处理 linkify 与文件名的冲突：.md 是国家域名后缀，linkify 会把裸文件名
// `handoff.md` 转成 `http://handoff.md` 外链（点击会跳到不存在的境外网站）。
// 若该文件名属于本轮真实产物，改指向真实下载地址；否则退回 <code> 纯文件名。
function normalizeFileLinks(tokens, byName) {
  for (const block of tokens) {
    const children = block.children
    if (!children || !children.length) continue
    for (let i = 0; i < children.length; i++) {
      if (children[i].type !== 'link_open') continue
      let depth = 1
      let j = i + 1
      while (j < children.length && depth > 0) {
        if (children[j].type === 'link_open') depth += 1
        if (children[j].type === 'link_close') depth -= 1
        if (depth > 0) j += 1
      }
      if (j >= children.length) continue
      const inner = children.slice(i + 1, j).map((t) => t.content || '').join('')
      const href = children[i].attrGet('href') || ''
      const target = byName.get(inner.trim())
      if (target) {
        children[i].attrSet('href', target)
      } else if (/^https?:\/\/[A-Za-z0-9_-]+\.md$/i.test(href)) {
        const codeToken = new children[i].constructor('code_inline', 'code', 0)
        codeToken.content = inner
        children.splice(i, j - i + 1, codeToken)
      }
      i = j
    }
  }
}

// 引用角标：把回答中的 [N] 渲染成 sup（DOMPurify 白名单保留 sup 与 class）
export function renderMarkdown(content, files = []) {
  if (!content) return ''
  const byName = new Map(
    (files || []).filter((f) => f && f.name && f.url).map((f) => [f.name, f.url])
  )
  const tokens = md.parse(String(content), {})
  normalizeFileLinks(tokens, byName)
  const rendered = md.renderer.render(tokens, md.options, {})
  const withCites = rendered.replace(/\[(\d{1,2})\]/g, '<sup class="cite-ref">$1</sup>')
  return DOMPurify.sanitize(withCites)
}
