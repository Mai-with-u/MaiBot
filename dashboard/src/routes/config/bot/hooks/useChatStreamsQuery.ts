import { useQuery } from '@tanstack/react-query'

import { getChatStreams } from '@/lib/chat-management-api'

export const CHAT_STREAMS_QUERY_KEY = ['chat-streams'] as const

/** 共享聊天流列表查询，复用 ['chat-streams'] 缓存避免多处并发重复拉取 */
export function useChatStreamsQuery() {
  return useQuery({
    queryKey: CHAT_STREAMS_QUERY_KEY,
    queryFn: () => getChatStreams(),
  })
}
