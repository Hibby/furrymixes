/* Random mix: pick a recording from the page's own RSS feed.
   One fetch per feed URL, reused across clicks; the random pick
   happens at click time, not when the feed is fetched. Buttons
   start hidden in the markup and only appear once we've confirmed
   their feed actually has items, so a known-empty scope never
   shows a dead-end control. */
(() => {
  const buttons = document.querySelectorAll('[data-random-feed]');
  if (!buttons.length) return;

  const cache = new Map();

  function parseFeedLinks(xmlText) {
    const doc = new DOMParser().parseFromString(xmlText, 'application/xml');
    if (doc.querySelector('parsererror')) return [];
    const links = [];
    doc.querySelectorAll('channel > item > link').forEach(node => {
      const href = node.textContent && node.textContent.trim();
      if (href) links.push(href);
    });
    return links;
  }

  function loadFeed(url) {
    if (!cache.has(url)) {
      cache.set(
        url,
        fetch(url, { credentials: 'omit' })
          .then(res => {
            if (!res.ok) throw new Error(`random-mix: feed ${url} returned ${res.status}`);
            return res.text();
          })
          .then(parseFeedLinks)
          .catch(() => [])
      );
    }
    return cache.get(url);
  }

  buttons.forEach(button => {
    const feedUrl = button.getAttribute('data-random-feed');
    if (!feedUrl) return;

    loadFeed(feedUrl).then(links => {
      if (links.length) button.hidden = false;
    });

    button.addEventListener('click', async () => {
      button.setAttribute('aria-busy', 'true');
      const links = await loadFeed(feedUrl);
      button.removeAttribute('aria-busy');
      if (!links.length) {
        button.hidden = true;
        return;
      }
      const pick = links[Math.floor(Math.random() * links.length)];
      window.location.href = pick;
    });
  });
})();
