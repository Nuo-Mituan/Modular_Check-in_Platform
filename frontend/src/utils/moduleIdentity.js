// A database ID can be reused after deleting and reinstalling a module.
export function sameModule(left, right) {
  return left != null && right != null && left.id === right.id
    && left.key === right.key && left.created_at === right.created_at
}
