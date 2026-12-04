(function () {
  const POLL_MS = 30000;

  function newNotificationsItem() {
    return document.querySelector('[data-inbox-link]');
  }

  async function refresh() {
    const item = newNotificationsItem();
    if (!item || document.hidden) return;
    try {
      const response = await fetch(item.dataset.inboxCountUrl, { credentials: 'same-origin' });
      if (!response.ok) return;
      const { count, label } = await response.json();
      item.toggleAttribute('data-inbox-unread', count > 0);
      item.setAttribute('aria-label', label);
      const text = item.querySelector('.menuitem-label');
      if (text) text.textContent = label;
    } catch (e) {
      // Try again on the next poll
    }
  }

  setInterval(refresh, POLL_MS);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
  });
})();
