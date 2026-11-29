import { render } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { DynamicConfigForm } from '../DynamicConfigForm'
import type { ConfigSchema, FieldSchema } from '@/types/config-schema'

function debounceField(name: string): FieldSchema {
  return {
    name,
    type: 'select',
    label: name,
    description: '',
    required: false,
    options: ['off', 'natural', 'steady'],
    'x-widget': 'discrete-slider',
    default: 'natural',
  }
}

function sliderIsDimmed(name: string): boolean {
  const schema: ConfigSchema = {
    className: 'ReplyTimingConfig',
    classDoc: '',
    fields: [debounceField(name)],
  }
  const { container, unmount } = render(
    <DynamicConfigForm
      schema={schema}
      values={{ planner_message_steering: true, [name]: 'natural' }}
      onChange={vi.fn()}
      basePath="chat.reply_timing"
    />,
  )
  const slider = container.querySelector('[data-dashboard-discrete-slider]')
  expect(slider).not.toBeNull()
  const dimmed = slider!.className.includes('opacity-50')
  unmount()
  return dimmed
}

describe('DynamicConfigForm with quick reaction mode on', () => {
  it('locks the group debounce slider', () => {
    expect(sliderIsDimmed('message_debounce_mode')).toBe(true)
  })

  it('leaves the private debounce slider usable', () => {
    expect(sliderIsDimmed('private_message_debounce_mode')).toBe(false)
  })
})
