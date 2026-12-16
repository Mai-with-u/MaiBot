import { describe, expect, it, vi } from 'vitest'
import { render, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import type { ConfigSchema, FieldSchema } from '@/types/config-schema'

import { DynamicConfigForm } from '../DynamicConfigForm'

const choices = ['balanced', 'fast']

function debounceField(name: string, label: string): FieldSchema {
  return {
    name,
    type: 'select',
    label,
    description: '',
    required: false,
    'x-widget': 'discrete-slider',
    options: [...choices],
  }
}

const schema: ConfigSchema = {
  className: 'ChatReplyTimingConfig',
  classDoc: '',
  fields: [
    {
      name: 'planner_message_steering',
      type: 'boolean',
      label: '快速反应模式',
      description: '',
      required: false,
    },
    debounceField('message_debounce_mode', '群聊消息防抖'),
    debounceField('private_message_debounce_mode', '私聊消息防抖'),
  ],
}

function debounceFieldRoot(container: HTMLElement, name: string) {
  const root = container.querySelector(`[data-dynamic-field="chat.reply_timing.${name}"]`)
  expect(root).toBeInstanceOf(HTMLElement)
  return root as HTMLElement
}

describe('DynamicConfigForm debounce lock', () => {
  it('快速反应模式开启时群聊与私聊防抖按钮仍可修改', async () => {
    const user = userEvent.setup()
    const onChange = vi.fn()

    const { container } = render(
      <DynamicConfigForm
        basePath="chat.reply_timing"
        schema={schema}
        values={{
          planner_message_steering: true,
          message_debounce_mode: 'balanced',
          private_message_debounce_mode: 'balanced',
        }}
        onChange={onChange}
      />
    )

    const groupButtons = within(debounceFieldRoot(container, 'message_debounce_mode')).getAllByRole(
      'button'
    )
    const privateButtons = within(
      debounceFieldRoot(container, 'private_message_debounce_mode')
    ).getAllByRole('button')

    for (const button of [...groupButtons, ...privateButtons]) {
      expect(button).not.toBeDisabled()
    }

    await user.click(
      within(debounceFieldRoot(container, 'message_debounce_mode')).getByRole('button', {
        name: 'fast',
      })
    )
    await user.click(
      within(debounceFieldRoot(container, 'private_message_debounce_mode')).getByRole('button', {
        name: 'fast',
      })
    )

    expect(onChange).toHaveBeenCalledWith('message_debounce_mode', 'fast')
    expect(onChange).toHaveBeenCalledWith('private_message_debounce_mode', 'fast')
  })

  it('按 x-collapsed-by-default 启用折叠，未声明的节保持不可折叠', async () => {
    const user = userEvent.setup()
    const collapsibleSchema: ConfigSchema = {
      className: 'RootConfig',
      classDoc: '',
      fields: [
        {
          name: 'collapsed_sec',
          type: 'object',
          label: '默认折叠节',
          description: '',
          required: false,
          'x-collapsed-by-default': true,
        },
        {
          name: 'normal_sec',
          type: 'object',
          label: '常驻展开节',
          description: '',
          required: false,
        },
      ],
      nested: {
        collapsed_sec: {
          className: 'CollapsedSec',
          classDoc: '默认折叠节',
          fields: [
            {
              name: 'hidden_flag',
              type: 'boolean',
              label: '折叠内开关',
              description: '',
              required: false,
            },
          ],
        },
        normal_sec: {
          className: 'NormalSec',
          classDoc: '常驻展开节',
          fields: [
            {
              name: 'visible_flag',
              type: 'boolean',
              label: '展开内开关',
              description: '',
              required: false,
            },
          ],
        },
      },
    }

    const { getByRole, queryByText, getByText } = render(
      <DynamicConfigForm
        schema={collapsibleSchema}
        values={{ collapsed_sec: { hidden_flag: false }, normal_sec: { visible_flag: true } }}
        onChange={vi.fn()}
      />
    )

    expect(getByText('展开内开关')).toBeInTheDocument()
    expect(queryByText('折叠内开关')).not.toBeInTheDocument()

    await user.click(getByRole('button', { name: '展开' }))
    expect(getByText('折叠内开关')).toBeInTheDocument()
  })
})
