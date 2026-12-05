import { createElement as h } from 'react'
import teamLogoUrl from './assets/team-logo.png'

export function TeamLogo({ size = 28, className }) {
  return h('span', {
    role: 'img',
    'aria-label': 'AgentTeam 标志',
    className,
    style: {
      display: 'inline-block',
      flexShrink: 0,
      width: size,
      height: size,
      verticalAlign: 'middle',
      backgroundColor: 'currentColor',
      mask: `url("${teamLogoUrl}") center / contain no-repeat`,
      WebkitMask: `url("${teamLogoUrl}") center / contain no-repeat`,
    },
  })
}
