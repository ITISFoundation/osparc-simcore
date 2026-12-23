/* eslint-disable no-undef */

const { test, expect } = require('@playwright/test');

import products from '../products.json';

const url = process.env.E2E_BASE_URL || products.osparc;
const longDescription = `${'Announcement details. '.repeat(100)}${'x'.repeat(250)}`;

/**
 * Creates an announcement returned by the mocked endpoint.
 * @param {string} id Announcement ID.
 * @param {string} title Announcement title.
 * @param {string} description Announcement description.
 * @returns {object} Announcement data.
 */
function announcement(id, title, description) {
  return {
    id,
    title,
    description,
    products: ['osparc', 's4l', 's4lacad', 's4llite', 'tis', 'tiplite'],
    start: '2020-01-01T00:00:00Z',
    end: '2099-01-01T00:00:00Z',
    link: null,
    widgets: ['login'],
  };
}

/**
 * Loads the login page with the supplied announcements.
 * @param {import('@playwright/test').Page} page Browser page.
 * @param {object[]} announcements Endpoint response data.
 */
async function openLogin(page, announcements) {
  await page.route('**/v0/announcements', route => route.fulfill({
    json: { data: announcements },
  }));
  await page.goto(url);
  await expect.poll(async () => page.evaluate(title => Array.from(document.querySelectorAll('div')).some(node => {
    const widget = qx.ui.core.Widget.getWidgetByElement(node);
    return node.textContent === title && widget && widget.isVisible();
  }), announcements[0].title)).toBe(true);
}

/**
 * Measures the announcement scroll area and login form.
 * @param {import('@playwright/test').Page} page Browser page.
 * @param {string} title Announcement title.
 * @returns {Promise<object|null>} Layout measurements.
 */
async function loginAnnouncementLayout(page, title) {
  return page.evaluate(titleText => {
    const element = Array.from(document.querySelectorAll('div')).find(node =>
      node.textContent === titleText && qx.ui.core.Widget.getWidgetByElement(node)
    );
    let widget = qx.ui.core.Widget.getWidgetByElement(element);
    while (widget && !(widget instanceof qx.ui.container.Scroll)) {
      widget = widget.getLayoutParent();
    }
    if (!widget) {
      return null;
    }
    const pane = widget.getChildControl('pane');
    const rect = widget.getContentElement().getDomElement().getBoundingClientRect();
    const email = document.querySelector('input[placeholder=" Email"]').getBoundingClientRect();
    return {
      bottom: rect.bottom,
      emailTop: email.top,
      height: rect.height,
      contentHeight: widget.getChildren()[0].getSizeHint().height,
      scrollY: pane.getScrollMaxY(),
      scrollX: pane.getScrollMaxX(),
    };
  }, title);
}

for (const viewport of [
  { width: 1920, height: 1080 },
  { width: 1366, height: 768 },
  { width: 390, height: 700 },
]) {
  test(`Login keeps a long announcement scrollable at ${viewport.width}x${viewport.height}`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await openLogin(page, [announcement('first', 'Long announcement', longDescription)]);
    const layout = await loginAnnouncementLayout(page, 'Long announcement');
    expect(layout).not.toBeNull();
    expect(layout.scrollY).toBeGreaterThan(0);
    expect(layout.scrollX).toBe(0);
    expect(layout.bottom).toBeLessThanOrEqual(layout.emailTop);
    await expect(page.getByTestId('loginSubmitBtn')).toBeInViewport();
  });
}

test('Login keeps a short announcement at its content height when space is available', async ({ page }) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await openLogin(page, [announcement('first', 'Short announcement', 'Short message')]);
  const layout = await loginAnnouncementLayout(page, 'Short announcement');
  expect(layout.scrollY).toBe(0);
  expect(layout.height).toBe(layout.contentHeight);
});

test('Login scrolls each announcement independently when the carousel contains a long message', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 768 });
  await openLogin(page, [
    announcement('first', 'First announcement', longDescription),
    announcement('second', 'Second announcement', 'Short message'),
  ]);
  const first = await loginAnnouncementLayout(page, 'First announcement');
  const second = await loginAnnouncementLayout(page, 'Second announcement');
  expect(first.scrollY).toBeGreaterThan(0);
  expect(first.scrollX).toBe(0);
  expect(second.scrollY).toBe(0);

  await page.evaluate(() => {
    const element = Array.from(document.querySelectorAll('div')).find(node =>
      node.textContent === 'First announcement' && qx.ui.core.Widget.getWidgetByElement(node)
    );
    let widget = qx.ui.core.Widget.getWidgetByElement(element);
    while (widget && !(widget instanceof osparc.widget.SlideBar)) {
      widget = widget.getLayoutParent();
    }
    widget.getChildControl('button-forward').getContentElement().getDomElement()
      .setAttribute('data-test-carousel-forward', '');
  });
  await page.locator('[data-test-carousel-forward]').click();
  await expect.poll(async () => page.evaluate(() => {
    const element = Array.from(document.querySelectorAll('div')).find(node =>
      node.textContent === 'Second announcement' && qx.ui.core.Widget.getWidgetByElement(node)
    );
    const rect = element.getBoundingClientRect();
    const email = document.querySelector('input[placeholder=" Email"]').getBoundingClientRect();
    return rect.left >= email.left && rect.right <= email.right;
  })).toBe(true);
});

test('Ribbon wraps a long announcement and keeps its controls within the viewport', async ({ page }) => {
  await page.setViewportSize({ width: 640, height: 900 });
  await openLogin(page, [announcement('first', 'Login announcement', 'Short message')]);
  await page.evaluate(description => {
    const root = qx.core.Init.getApplication().getRoot();
    const box = new qx.ui.container.Composite(new qx.ui.layout.VBox());
    const ribbon = osparc.notification.RibbonNotifications.getInstance();
    ribbon.addNotification(new osparc.notification.RibbonNotification(description, 'announcement', true));
    box.add(ribbon);
    box.add(new qx.ui.basic.Label('Navigation').set({ height: 30 }));
    root.add(box, { top: 0, left: 0, right: 0 });
    window.announcementTestBox = box;
  }, `Ribbon announcement: First line<br>${'Announcement details. '.repeat(20)}${'x'.repeat(100)}`);

  await expect.poll(async () => page.evaluate(() => {
    const navigation = window.announcementTestBox.getChildren()[1];
    const text = Array.from(document.querySelectorAll('div')).find(node =>
      node.textContent.startsWith(' Ribbon announcement:') &&
      qx.ui.core.Widget.getWidgetByElement(node)?.classname === 'qx.ui.basic.Label'
    );
    const label = qx.ui.core.Widget.getWidgetByElement(text);
    let row = label.getLayoutParent();
    while (row && !(row instanceof qx.ui.container.Composite)) {
      row = row.getLayoutParent();
    }
    if (!row || !row.getBounds()) {
      return null;
    }
    const [, close, dontShow] = row.getChildren();
    const nav = navigation.getContentElement().getDomElement().getBoundingClientRect();
    const bounds = [close, dontShow].map(button =>
      button.getContentElement().getDomElement().getBoundingClientRect()
    );
    return {
      height: row.getBounds().height,
      horizontalOverflow: text.scrollWidth > text.clientWidth,
      verticalOverflow: text.scrollHeight > text.clientHeight,
      lineBreakPreserved: !!text.querySelector('br'),
      controlsInside: bounds.every(rect => rect.left >= 0 && rect.right <= innerWidth),
      navigationBelow: nav.top >= row.getBounds().height,
      multiline: row.getBounds().height > 30,
    };
  })).toMatchObject({
    horizontalOverflow: false,
    verticalOverflow: false,
    lineBreakPreserved: true,
    controlsInside: true,
    navigationBelow: true,
    multiline: true,
  });
});
