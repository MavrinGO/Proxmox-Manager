import React, { useEffect, useRef, useState } from 'react'
import { ChevronDown } from 'lucide-react'

export type Language = string

type Dictionary = Record<string, string>
type LocaleResource = Record<string, string>

const modules = import.meta.glob('./locales/*.json', { eager: true, import: 'default' }) as Record<string, LocaleResource>
const dictionaries: Record<string, LocaleResource> = Object.fromEntries(
  Object.entries(modules).map(([path, value]) => [path.match(/\/([^/]+)\.json$/)?.[1] || 'ru', value]),
)
const russian = dictionaries.ru || {}
const configuredDefault = import.meta.env.VITE_DEFAULT_LANGUAGE?.trim()
export const DEFAULT_LANGUAGE: Language = configuredDefault && dictionaries[configuredDefault] ? configuredDefault : 'ru'

export function getInitialLanguage(): Language {
  const saved = localStorage.getItem('pm-language')
  return saved && dictionaries[saved] ? saved : DEFAULT_LANGUAGE
}

export function textMap(language: string): Dictionary {
  const target = dictionaries[language] || russian
  return Object.fromEntries(Object.entries(russian).filter(([key, value]) => !key.startsWith('__') && typeof value === 'string').map(([key, value]) => [value, target[key] || value]))
}

export function t(key: string, language: string = getInitialLanguage()): string {
  const resource = dictionaries[language] || russian
  return resource[key] || russian[key] || key
}

function translate(value: string, map: Dictionary): string {
  const leading = value.match(/^\s*/)?.[0] || ''
  const trailing = value.match(/\s*$/)?.[0] || ''
  const core = value.slice(leading.length, value.length - trailing.length || undefined)
  if (map[core]) return `${leading}${map[core]}${trailing}`
  // Translate multi-word fragments too, so dynamic JSX text (labels + values) stays localized.
  const dynamicWords = new Set(['\u043e\u0434\u043d\u043e\u0432\u0440\u0435\u043c\u0435\u043d\u043d\u043e', '\u043e\u0441\u0442\u0430\u043d\u043e\u0432\u043b\u0435\u043d\u043e', '\u0441\u0432\u043e\u0431\u043e\u0434\u043d\u043e', '\u041b\u043e\u0433\u0438\u043d:', '\u041f\u0430\u0440\u043e\u043b\u044c:', 'SSH-\u043a\u043b\u044e\u0447:', '\u0432\u044b\u0431\u0440\u0430\u043d\u043e', '\u0441\u0442\u0430\u043d\u0434\u0430\u0440\u0442\u043d\u0430\u044f', '\u0422\u0440\u0435\u0431\u0443\u0435\u0442\u0441\u044f \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u0438\u0435', '\u041e\u0421:'])
  const fragments = Object.keys(map).filter(key => key.length > 3 && (/\s/.test(key) || dynamicWords.has(key))).sort((a, b) => b.length - a.length)
  if (!fragments.length) return value
  const escaped = fragments.map(key => key.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
  const matcher = new RegExp(`(^|[^\\p{L}\\p{N}_])(${escaped.join('|')})(?=$|[^\\p{L}\\p{N}_])`, 'gu')
  return `${leading}${core.replace(matcher, (_whole, boundary: string, match: string) => boundary + (map[match] || match))}${trailing}`
}

const sourceText = new WeakMap<Node, { source: string; rendered: string }>()
const sourceAttributes = new WeakMap<Element, Map<string, { source: string; rendered: string }>>()

function translateDom(root: ParentNode, map: Dictionary) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT)
  let node: Node | null
  while ((node = walker.nextNode())) {
    const parent = node.parentElement
    if (!parent || parent.closest('script,style,textarea,pre,code,[contenteditable="true"],[data-no-translate]')) continue
    const current = node.nodeValue || ''
    let state = sourceText.get(node)
    if (!state) { state = { source: current, rendered: current }; sourceText.set(node, state) }
    else if (current !== state.rendered) state.source = current
    const localized = translate(state.source, map)
    state.rendered = localized
    if (current !== localized) node.nodeValue = localized
  }
  const elements = root instanceof Element ? [root, ...root.querySelectorAll('*')] : root.querySelectorAll('*')
  for (const element of elements) {
    if (element.closest('[data-no-translate]')) continue
    let originals = sourceAttributes.get(element)
      if (!originals) { originals = new Map(); sourceAttributes.set(element, originals) }
    for (const attribute of ['title', 'aria-label', 'aria-description', 'placeholder', 'alt']) {
      const value = element.getAttribute(attribute)
      if (value === null) continue
      let state = originals.get(attribute)
      if (!state) { state = { source: value, rendered: value }; originals.set(attribute, state) }
      else if (value !== state.rendered) state.source = value
      const localized = translate(state.source, map)
      state.rendered = localized
      if (value !== localized) element.setAttribute(attribute, localized)
    }
  }
}

export function TranslateTree({ language, children }: { language: string; children: React.ReactNode }) {
  useEffect(() => {
    const root = document.body
    const map = textMap(language)
    translateDom(root, map)
    const observer = new MutationObserver(records => {
      for (const record of records) {
        if (record.type === 'characterData' && record.target.parentElement) {
          translateDom(record.target.parentElement, map)
        } else {
          if (record.target instanceof Element) translateDom(record.target, map)
          for (const added of record.addedNodes) if (added instanceof Element) translateDom(added, map)
          if (record.type === 'attributes' && record.target instanceof Element) translateDom(record.target, map)
        }
      }
    })
    observer.observe(root, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['title', 'aria-label', 'aria-description', 'placeholder', 'alt'] })
    return () => observer.disconnect()
  }, [language])
  return <>{children}</>
}

export function LanguageSelector({ language, onChange }: { language: Language; onChange: (language: Language) => void }) {
  const [open, setOpen] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const closeOutside = (event: PointerEvent) => { if (!root.current?.contains(event.target as Node)) setOpen(false) }
    const closeOnEscape = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false) }
    document.addEventListener('pointerdown', closeOutside)
    document.addEventListener('keydown', closeOnEscape)
    return () => { document.removeEventListener('pointerdown', closeOutside); document.removeEventListener('keydown', closeOnEscape) }
  }, [])
  return <div className="language-picker" data-no-translate="true" ref={root}>
    <button className="language-trigger" type="button" aria-label={t('language', language)} aria-haspopup="listbox" aria-expanded={open} onClick={() => setOpen(value => !value)}>
      <span className="language-code" aria-hidden="true">{language.toUpperCase()}</span><ChevronDown className="language-chevron" size={13} aria-hidden="true"/>
    </button>
    {open && <div className="language-menu" role="listbox" aria-label={t('language', language)}>{Object.entries(dictionaries).map(([code, resource]) => {
      const name = resource.__name || code.toUpperCase()
      return <button key={code} type="button" role="option" aria-selected={language === code} className={language === code ? 'selected' : ''} onClick={() => { onChange(code); setOpen(false) }}><span className="language-code" aria-hidden="true">{code.toUpperCase()}</span><span>{name}</span></button>
    })}</div>}
  </div>
}
