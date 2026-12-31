import { ADMIN_TOKEN_KEY } from './client'

export function generatedFilePath(href) {
  if (!href) return ''
  try {
    const url = new URL(href, window.location.origin)
    const isGeneratedDoc =
      /^\/api\/v1\/conversation\/file\/[A-Za-z0-9_.-]+$/.test(url.pathname)
    const isRccArtifact =
      /^\/api\/v1\/training\/rcc\/rounds\/[A-Za-z0-9_-]{1,64}\/artifacts\/[A-Za-z0-9][A-Za-z0-9_-]*\.(?:md|json)$/.test(
        url.pathname
      )
    const isIctArtifact =
      /^\/api\/v1\/training\/ict\/rounds\/[0-9]{8}-[0-9]{6}-[0-9a-f]{8}\/artifacts\/(?:score\.md|index\.csv)$/.test(
        url.pathname
      )
    if (url.origin === window.location.origin && (isGeneratedDoc || isRccArtifact || isIctArtifact)) {
      return url.pathname
    }
  } catch {
    return ''
  }
  return ''
}

export async function downloadGeneratedFile(href, filename) {
  const path = generatedFilePath(href)
  if (!path) throw new Error('文件链接无效')

  const token = localStorage.getItem(ADMIN_TOKEN_KEY)
  const response = await fetch(path, {
    headers: token ? { 'X-Admin-Token': token } : {},
    cache: 'no-store',
    redirect: 'error',
  })

  // 业务错误可能是 HTTP 200 + JSON 信封，只有附件才能保存成文件。
  if (!response.ok || !response.headers.get('content-disposition')?.startsWith('attachment;')) {
    const error = await response.json().catch(() => null)
    throw new Error(error?.message || '文件下载失败，请稍后重试')
  }

  const blobUrl = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = blobUrl
  link.download = filename || path.split('/').pop()
  document.body.appendChild(link)
  link.click()
  link.remove()
  // 给浏览器留出读取 Blob 的时间。
  setTimeout(() => URL.revokeObjectURL(blobUrl), 1000)
}
