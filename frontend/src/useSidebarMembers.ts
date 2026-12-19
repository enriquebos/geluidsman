import { useLayoutEffect, useRef } from 'react'

export function useSidebarMembers() {
  const sidebar = useRef<HTMLElement>(null)
  useLayoutEffect(() => {
    const element = sidebar.current
    if (!element) return
    const update = () => {
      const members = element.querySelector<HTMLElement>('.sidebar-members')
      const list = members?.querySelector<HTMLElement>(':scope > div')
      const collapse = element.querySelector<HTMLElement>('.sidebar-collapse')
      if (!members || !list || !collapse) return
      observer.observe(members)
      observer.observe(list)
      const bottom = list.getBoundingClientRect().top + list.scrollHeight + parseFloat(getComputedStyle(members).paddingBottom)
      members.dataset.crowded = String(bottom > collapse.getBoundingClientRect().top)
    }
    const observer = new ResizeObserver(update)
    observer.observe(element)
    const collapse = element.querySelector('.sidebar-collapse')
    if (collapse) observer.observe(collapse)
    const changes = new MutationObserver(update)
    changes.observe(element, { childList: true, subtree: true })
    update()
    return () => { observer.disconnect(); changes.disconnect() }
  }, [])
  return sidebar
}
