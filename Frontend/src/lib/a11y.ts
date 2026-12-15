/**
 * Shared accessibility helpers for CredX frontend pages.
 * Keeps native HTML controls primary while preserving pointer conveniences
 * and WAI-ARIA keyboard interaction patterns.
 */

const INTERACTIVE_SELECTOR =
  'a, button, input, select, textarea, label, summary, [role="button"], [role="link"]';

/**
 * Enhances table rows that contain a native `<a href="...">` link so pointer
 * users can click anywhere on the row to navigate, without emulating links
 * for keyboard or assistive technology users (avoids WCAG Failure F42).
 *
 * Ignores clicks on nested interactive elements, non-primary mouse buttons,
 * modifier clicks, and clicks that occur while text is selected.
 */
export function bindClickableRows(
  root: ParentNode,
  rowSelector = 'tr.clickable',
): void {
  root.querySelectorAll<HTMLTableRowElement>(rowSelector).forEach((row) => {
    row.addEventListener('click', (event: MouseEvent) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      ) {
        return;
      }

      const target = event.target as HTMLElement | null;
      if (target?.closest(INTERACTIVE_SELECTOR)) {
        return;
      }

      const selection = window.getSelection();
      if (selection && selection.toString().trim().length > 0) {
        return;
      }

      const link = row.querySelector<HTMLAnchorElement>('a.row-link[href], a[href]');
      if (link) {
        window.location.assign(link.href);
      }
    });
  });
}

export interface TablistOptions {
  tablist: HTMLElement;
  panels: HTMLElement[];
  initialTab?: string;
  idPrefix?: string;
  onSelect?: (tabId: string) => void;
}

/**
 * Initializes a WAI-ARIA tablist widget with `aria-selected`, `aria-controls`,
 * `role="tabpanel"`, `aria-labelledby`, roving `tabindex`, and ArrowLeft,
 * ArrowRight, Home, and End keyboard navigation.
 */
export function initTablist({
  tablist,
  panels,
  initialTab,
  idPrefix = 'tab',
  onSelect,
}: TablistOptions): void {
  tablist.setAttribute('role', 'tablist');

  const tabs = Array.from(
    tablist.querySelectorAll<HTMLButtonElement>('[role="tab"]'),
  );
  if (tabs.length === 0) return;

  const panelForTab = (tab: HTMLButtonElement, index: number): HTMLElement | undefined => {
    const key = tab.dataset.tab;
    if (key) {
      const byData = panels.find((panel) => panel.dataset.pane === key);
      if (byData) return byData;
    }
    return panels[index];
  };

  tabs.forEach((tab, index) => {
    const key = tab.dataset.tab || String(index);
    if (!tab.id) {
      tab.id = `${idPrefix}-tab-${key}`;
    }
    tab.type = 'button';
    tab.setAttribute('role', 'tab');

    const panel = panelForTab(tab, index);
    if (panel) {
      if (!panel.id) {
        panel.id = `${idPrefix}-panel-${key}`;
      }
      panel.setAttribute('role', 'tabpanel');
      panel.setAttribute('aria-labelledby', tab.id);
      tab.setAttribute('aria-controls', panel.id);
    }
  });

  let activeIndex = 0;
  if (initialTab) {
    const found = tabs.findIndex((tab) => tab.dataset.tab === initialTab);
    if (found >= 0) activeIndex = found;
  } else {
    const found = tabs.findIndex(
      (tab) => tab.getAttribute('aria-selected') === 'true' || tab.classList.contains('active'),
    );
    if (found >= 0) activeIndex = found;
  }

  const activate = (nextIndex: number, moveFocus: boolean): void => {
    const normalized = ((nextIndex % tabs.length) + tabs.length) % tabs.length;
    activeIndex = normalized;

    tabs.forEach((tab, index) => {
      const selected = index === normalized;
      tab.setAttribute('aria-selected', selected ? 'true' : 'false');
      tab.tabIndex = selected ? 0 : -1;
      tab.classList.toggle('active', selected);

      const panel = panelForTab(tab, index);
      if (panel) {
        panel.hidden = !selected;
      }
    });

    const currentTab = tabs[normalized];
    if (moveFocus) {
      currentTab.focus();
    }
    onSelect?.(currentTab.dataset.tab || String(normalized));
  };

  activate(activeIndex, false);

  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => {
      activate(index, false);
    });

    tab.addEventListener('keydown', (event: KeyboardEvent) => {
      switch (event.key) {
        case 'ArrowRight':
          event.preventDefault();
          activate(index + 1, true);
          break;
        case 'ArrowLeft':
          event.preventDefault();
          activate(index - 1, true);
          break;
        case 'Home':
          event.preventDefault();
          activate(0, true);
          break;
        case 'End':
          event.preventDefault();
          activate(tabs.length - 1, true);
          break;
        default:
          break;
      }
    });
  });
}
