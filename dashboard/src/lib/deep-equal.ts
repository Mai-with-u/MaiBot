/** 递归比较任意 JSON/普通对象的结构与值是否相等。 */
export function isDeepEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true
  if (typeof left !== typeof right || left === null || right === null) return false
  if (Array.isArray(left) || Array.isArray(right)) {
    if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) {
      return false
    }
    return left.every((item, index) => isDeepEqual(item, right[index]))
  }
  if (typeof left === 'object' && typeof right === 'object') {
    const leftObj = left as Record<string, unknown>
    const rightObj = right as Record<string, unknown>
    const leftKeys = Object.keys(leftObj)
    const rightKeys = Object.keys(rightObj)
    if (leftKeys.length !== rightKeys.length) return false
    return leftKeys.every(
      (key) =>
        Object.prototype.hasOwnProperty.call(rightObj, key) &&
        isDeepEqual(leftObj[key], rightObj[key])
    )
  }
  return false
}
