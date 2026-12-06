import type { ModelInfo, ProviderConfig } from './types'

type ExtraParams = Record<string, unknown>

export type EmbeddingEncodingFormatChoice = 'default' | 'float' | 'base64' | 'omit'

function isRecord(value: unknown): value is ExtraParams {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function supportsEmbeddingEncodingFormat(
  model: ModelInfo | null,
  provider?: ProviderConfig
): boolean {
  if (provider?.client_type !== 'openai' && provider?.client_type !== 'openai_responses')
    return false
  if (model?.model_type === 'embedding') return true
  if (model?.model_type !== 'image_embedding') return false

  // 图片嵌入只有显式请求模板和硅基流动的自动模板走 OpenAI /embeddings 接口。
  const params = model.extra_params ?? {}
  if ('image_embedding_input' in params || 'image_embedding_body' in params) return true
  const address = provider.base_url.trim()
  try {
    const url = new URL(address.includes('://') ? address : `http://${address}`)
    return (
      ['http:', 'https:'].includes(url.protocol) &&
      ['api.siliconflow.cn', 'api.siliconflow.com'].includes(url.hostname) &&
      ['/v1', '/v1/chat/completions'].includes(url.pathname.replace(/\/+$/, ''))
    )
  } catch {
    return false
  }
}

export function getEmbeddingEncodingFormat(
  params: ExtraParams,
  imageEmbedding: boolean
): EmbeddingEncodingFormatChoice | '' {
  const request =
    imageEmbedding && isRecord(params.image_embedding_body)
      ? { ...params, ...params.image_embedding_body }
      : params
  const body = isRecord(request.body) ? request.body : {}
  const value = 'encoding_format' in request ? request.encoding_format : body.encoding_format
  if (value === undefined) return 'default'
  if (value === 'omit' || value === null || value === '') return 'omit'
  if (value === 'float' || value === 'base64') return value
  return ''
}

function clearEncodingFormat(params: ExtraParams): ExtraParams {
  const next = { ...params }
  delete next.encoding_format
  if (isRecord(next.body) && 'encoding_format' in next.body) {
    const body = { ...next.body }
    delete body.encoding_format
    next.body = body
  }
  return next
}

export function setEmbeddingEncodingFormat(
  params: ExtraParams,
  value: string,
  imageEmbedding: boolean
): ExtraParams {
  const next = clearEncodingFormat(params)
  if (imageEmbedding && isRecord(next.image_embedding_body)) {
    next.image_embedding_body = clearEncodingFormat(next.image_embedding_body)
  }
  if (value === 'float' || value === 'base64' || value === 'omit') next.encoding_format = value
  return next
}
