/**
 * API 提供商接口定义
 */
export interface APIProvider {
  name: string
  base_url: string
  api_key: string
  client_type: string
  default_headers?: Record<string, string>
  max_retry?: number | null
  timeout?: number | null
  retry_interval?: number | null
}

/**
 * 表单验证错误
 */
export interface FormErrors {
  name?: string
  base_url?: string
}
