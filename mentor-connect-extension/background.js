// Service worker: opens LinkedIn profile in a background tab, extracts HTML, closes tab.

function waitForTabComplete(tabId, timeoutMs = 25000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(onUpdated);
      reject(new Error('Timed out waiting for LinkedIn page to load.'));
    }, timeoutMs);

    function onUpdated(updatedId, info) {
      if (updatedId === tabId && info.status === 'complete') {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(onUpdated);
        resolve();
      }
    }
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function fetchLinkedInHtml(rawUrl) {
  let targetUrl = String(rawUrl || '').trim();
  if (!/^https?:\/\//i.test(targetUrl)) {
    targetUrl = 'https://' + targetUrl;
  }
  if (!/^https:\/\/([a-z0-9-]+\.)?linkedin\.com\/in\//i.test(targetUrl)) {
    return { success: false, message: 'Enter a valid LinkedIn profile URL (linkedin.com/in/...).' };
  }

  let tab = null;
  try {
    tab = await chrome.tabs.create({ url: targetUrl, active: false });
    await waitForTabComplete(tab.id);

    // Wait for LinkedIn SPA <main> / profile text to hydrate (up to 6s)
    for (let i = 0; i < 12; i++) {
      await sleep(500);
      const [{ result: ready }] = await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: () => {
          const u = location.href.toLowerCase();
          if (u.includes('authwall') || u.includes('/login') || u.includes('/uas/')) return 'authwall';
          const main = document.querySelector('main');
          const txt = document.body ? document.body.innerText.trim() : '';
          if (main && txt.length > 400) return 'ready';
          return 'wait';
        },
      });
      if (ready === 'authwall' || ready === 'ready') break;
    }

    // Incrementally scroll the full page so LinkedIn lazy-loads About, Experience, Education, Skills, and Certifications
    for (const ratio of [0.25, 0.5, 0.75, 1.0]) {
      await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (r) => window.scrollTo(0, Math.floor((document.body.scrollHeight || 3000) * r)),
        args: [ratio],
      });
      await sleep(750);
    }
    await sleep(600);

    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => {
        const main = document.querySelector('main');
        const txt = (main && main.innerText && main.innerText.trim().length > 150)
          ? main.innerText
          : (document.body ? document.body.innerText : '');
        return { url: location.href, text: txt };
      },
    });

    const finalUrl = String((result && result.url) || '').toLowerCase();
    const bodyText = String((result && result.text) || '').trim();
    if (
      finalUrl.includes('authwall') ||
      finalUrl.includes('/login') ||
      finalUrl.includes('/uas/') ||
      (/sign in|join now/i.test(bodyText.slice(0, 600)) && !/\b(experience|education)\b/i.test(bodyText))
    ) {
      return {
        success: false,
        message: 'LinkedIn asked you to sign in. Open LinkedIn in this browser, log in, then try again.',
      };
    }
    if (!bodyText || bodyText.length < 40) {
      return { success: false, message: 'Could not read LinkedIn profile text.' };
    }
    // Prepend canonical URL so parse_page_text captures linkedin_url; avoids 400KB HTML truncation
    return { success: true, html: result.url + '\n' + bodyText.slice(0, 390000) };
  } catch (err) {
    return { success: false, message: (err && err.message) || 'Extension failed to read LinkedIn tab.' };
  } finally {
    if (tab && tab.id) {
      chrome.tabs.remove(tab.id).catch(() => {});
    }
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.action !== 'mcFetchLinkedIn') return false;
  fetchLinkedInHtml(msg.url).then(sendResponse);
  return true; // keep async message channel open
});
