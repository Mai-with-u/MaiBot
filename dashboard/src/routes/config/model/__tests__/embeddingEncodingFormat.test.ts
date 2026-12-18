// @vitest-environment node
import { describe, expect, it } from 'vitest'

import { getEmbeddingEncodingFormat, setEmbeddingEncodingFormat } from '../embeddingEncodingFormat'

describe('embeddingEncodingFormat', () => {
  it('未设置时为 default，float 与 base64 原样返回', () => {
    expect(getEmbeddingEncodingFormat({}, false)).toBe('default')
    expect(getEmbeddingEncodingFormat({ encoding_format: 'float' }, false)).toBe('float')
    expect(getEmbeddingEncodingFormat({ encoding_format: 'base64' }, false)).toBe('base64')
  })

  it('显式 omit、null 或空字符串都读成 omit', () => {
    expect(getEmbeddingEncodingFormat({ encoding_format: 'omit' }, false)).toBe('omit')
    expect(getEmbeddingEncodingFormat({ encoding_format: null }, false)).toBe('omit')
    expect(getEmbeddingEncodingFormat({ encoding_format: '' }, false)).toBe('omit')
    expect(getEmbeddingEncodingFormat({ body: { encoding_format: 'omit' } }, false)).toBe('omit')
    expect(getEmbeddingEncodingFormat({ body: { encoding_format: null } }, false)).toBe('omit')
  })

  it('图片嵌入优先读取 image_embedding_body 中的格式', () => {
    expect(
      getEmbeddingEncodingFormat(
        {
          encoding_format: 'float',
          image_embedding_body: { encoding_format: 'omit' },
        },
        true
      )
    ).toBe('omit')
    expect(
      getEmbeddingEncodingFormat(
        {
          image_embedding_body: { body: { encoding_format: 'base64' } },
        },
        true
      )
    ).toBe('base64')
  })

  it('default 删除顶层和 body 中的 encoding_format', () => {
    const next = setEmbeddingEncodingFormat(
      {
        encoding_format: 'base64',
        body: { encoding_format: 'float', model: 'keep' },
        temperature: 0,
      },
      'default',
      false
    )

    expect(next).not.toHaveProperty('encoding_format')
    expect(next.body).toEqual({ model: 'keep' })
    expect(next.temperature).toBe(0)
    expect(getEmbeddingEncodingFormat(next, false)).toBe('default')
  })

  it.each(['float', 'base64', 'omit'] as const)('写入 %s 并清掉 body.encoding_format', (value) => {
    const next = setEmbeddingEncodingFormat(
      {
        body: { encoding_format: 'float', model: 'keep' },
      },
      value,
      false
    )

    expect(next.encoding_format).toBe(value)
    expect(next.body).toEqual({ model: 'keep' })
    expect(getEmbeddingEncodingFormat(next, false)).toBe(value)
  })

  it('图片嵌入写入 omit 时同时清掉请求模板里的 encoding_format', () => {
    const next = setEmbeddingEncodingFormat(
      {
        encoding_format: 'float',
        image_embedding_body: {
          encoding_format: 'base64',
          body: { encoding_format: 'float', input: 'image' },
        },
      },
      'omit',
      true
    )

    expect(next.encoding_format).toBe('omit')
    expect(next.image_embedding_body).toEqual({ body: { input: 'image' } })
    expect(getEmbeddingEncodingFormat(next, true)).toBe('omit')
  })
})
