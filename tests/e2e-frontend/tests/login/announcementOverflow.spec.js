/* eslint-disable no-undef */

const { test, expect } = require('@playwright/test');

import products from '../products.json';

test.use({ launchOptions: { slowMo: 0 } });
test.describe.configure({ mode: 'parallel' });

const url = process.env.E2E_BASE_URL || products.osparc;
const tipUrl = process.env.E2E_BASE_URL ? new URL('/tis', url).href : products.tis;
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
      scrollPosition: pane.getScrollY(),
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

for (const { announcementCount, width, height, shortAnnouncement } of [
  { announcementCount: 0, width: 1366, height: 600 },
  { announcementCount: 1, width: 1366, height: 600 },
  { announcementCount: 2, width: 1366, height: 600 },
  { announcementCount: 1, width: 1366, height: 600, shortAnnouncement: true },
  { announcementCount: 0, width: 1920, height: 1080 },
]) {
  test(`TIP keeps the disclaimer readable at ${width}x${height} with ${announcementCount} ${shortAnnouncement ? 'short ' : ''}announcements`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const announcements = [
      announcement('first', 'Long announcement', shortAnnouncement ? 'Short message' : longDescription),
      announcement('second', 'Second announcement', longDescription),
    ].slice(0, announcementCount);
    await page.route('**/v0/announcements', route => route.fulfill({ json: { data: announcements } }));
    await page.goto(tipUrl);
    await expect.poll(() => page.evaluate(() => osparc.product.Utils.getProductName())).toBe('tis');
    await expect(page.getByTestId('loginUserEmailFld')).toBeVisible();
    await expect(page.locator('div[qxclass="qx.ui.basic.Label"]').filter({ hasText: /^Disclaimer$/ })).toBeVisible();

    const getLayout = () => page.evaluate(() => {
      const title = Array.from(document.querySelectorAll('div')).find(node =>
        node.textContent === 'Disclaimer' && qx.ui.core.Widget.getWidgetByElement(node)?.classname === 'qx.ui.basic.Label'
      );
      let disclaimer = qx.ui.core.Widget.getWidgetByElement(title);
      while (disclaimer && !(disclaimer instanceof qx.ui.container.Scroll) && !(disclaimer instanceof osparc.auth.ui.LoginView)) {
        disclaimer = disclaimer.getLayoutParent();
      }
      if (!(disclaimer instanceof qx.ui.container.Scroll)) {
        return null;
      }
      const pane = disclaimer.getChildControl('pane');
      const rect = disclaimer.getContentElement().getDomElement().getBoundingClientRect();
      let login = disclaimer;
      while (!(login instanceof osparc.auth.LoginWithDecorators)) {
        login = login.getLayoutParent();
      }
      const footer = login.getChildControl('footer').getContentElement().getDomElement().getBoundingClientRect();
      disclaimer.getContentElement().getDomElement().setAttribute('data-test-disclaimer-scroll', '');
      return {
        scrollY: pane.getScrollMaxY(),
        scrollX: pane.getScrollMaxX(),
        height: rect.height,
        bottom: rect.bottom,
        footerTop: footer.top,
        footerBottom: footer.bottom,
      };
    });
    if (announcementCount) {
      await expect.poll(async () => (await getLayout())?.scrollY).toBeGreaterThan(0);
    } else if (height === 1080) {
      await expect.poll(async () => (await getLayout())?.scrollY).toBe(0);
    }
    await expect.poll(async () => (await getLayout())?.footerBottom).toBeLessThanOrEqual(height);
    const layout = await getLayout();
    expect(layout.scrollX).toBe(0);
    expect(layout.bottom).toBeLessThan(layout.footerTop);
    await expect(page.getByTestId('loginSubmitBtn')).toBeInViewport();

    if (announcementCount) {
      const announcementLayout = await loginAnnouncementLayout(page, 'Long announcement');
      expect(announcementLayout.scrollX).toBe(0);
      if (shortAnnouncement) {
        expect(announcementLayout.scrollY).toBe(0);
        expect(announcementLayout.height).toBeLessThan(layout.height);
      } else {
        expect(announcementLayout.scrollY).toBeGreaterThan(0);
        expect(announcementLayout.height).toBeGreaterThan(layout.height / 2);
        expect(layout.height).toBeGreaterThan(announcementLayout.height / 2);
      }
      const disclaimer = page.locator('[data-test-disclaimer-scroll]');
      await disclaimer.hover();
      for (let i = 0; i < 12; i++) {
        await page.mouse.wheel(0, 400);
      }
      await expect.poll(() => page.evaluate(() => {
        const widget = qx.ui.core.Widget.getWidgetByElement(document.querySelector('[data-test-disclaimer-scroll]'));
        const pane = widget.getChildControl('pane');
        return pane.getScrollY() === pane.getScrollMaxY();
      })).toBe(true);
      expect((await loginAnnouncementLayout(page, 'Long announcement')).scrollPosition).toBe(0);
      if (!shortAnnouncement) {
        const disclaimerPosition = await page.evaluate(() => {
          const widget = qx.ui.core.Widget.getWidgetByElement(document.querySelector('[data-test-disclaimer-scroll]'));
          return widget.getChildControl('pane').getScrollY();
        });
        await page.locator('div[qxclass="qx.ui.basic.Label"]').filter({ hasText: /^Long announcement$/ }).hover();
        await page.mouse.wheel(0, 400);
        await expect.poll(async () => (await loginAnnouncementLayout(page, 'Long announcement')).scrollPosition).toBeGreaterThan(0);
        expect(await page.evaluate(() => {
          const widget = qx.ui.core.Widget.getWidgetByElement(document.querySelector('[data-test-disclaimer-scroll]'));
          return widget.getChildControl('pane').getScrollY();
        })).toBe(disclaimerPosition);
      }
    }
  });
}

test('TIP allows the whole login page to scroll when its minimum content exceeds the viewport', async ({ page }) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.route('**/v0/announcements', route => route.fulfill({
    json: { data: [announcement('first', 'Long announcement', longDescription)] },
  }));
  await page.goto(tipUrl);
  await expect(page.getByTestId('loginUserEmailFld')).toBeVisible();
  await expect(page.locator('div[qxclass="qx.ui.basic.Label"]').filter({ hasText: /^Disclaimer$/ })).toBeVisible();
  await page.setViewportSize({ width: 1366, height: 320 });
  const outerScroll = () => page.evaluate(() => {
    let widget = qx.ui.core.Widget.getWidgetByElement(document.querySelector('input[placeholder=" Email"]'));
    while (widget && !(widget instanceof osparc.auth.LoginWithDecorators)) {
      widget = widget.getLayoutParent();
    }
    return widget.getLayoutParent().getScrollMaxY();
  });
  await expect.poll(outerScroll).toBeGreaterThan(0);
  await page.mouse.move(50, 300);
  for (let i = 0; i < 10; i++) {
    await page.mouse.wheel(0, 1000);
  }
  await expect.poll(() => page.evaluate(() => {
    let widget = qx.ui.core.Widget.getWidgetByElement(document.querySelector('input[placeholder=" Email"]'));
    while (widget && !(widget instanceof osparc.auth.LoginWithDecorators)) {
      widget = widget.getLayoutParent();
    }
    const pane = widget.getLayoutParent();
    const footer = widget.getChildControl('footer').getContentElement().getDomElement().getBoundingClientRect();
    return pane.getScrollY() > 0 && footer.bottom <= window.innerHeight;
  })).toBe(true);
  await page.setViewportSize({ width: 1920, height: 1080 });
  await expect(page.getByTestId('loginSubmitBtn')).toBeInViewport();
});

test('TIP returns to the login layout after opening the password reset page', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 600 });
  await page.route('**/v0/announcements', route => route.fulfill({
    json: { data: [announcement('first', 'Long announcement', longDescription)] },
  }));
  await page.goto(tipUrl);
  await expect(page.getByTestId('loginUserEmailFld')).toBeVisible();
  await page.getByTestId('loginForgotPasswordBtn').click();
  await expect(page.getByPlaceholder('Type your registration email')).toBeVisible();
  await page.locator('div[qxclass="qx.ui.basic.Label"]').filter({ hasText: /^Cancel$/ }).click();
  await expect(page.getByTestId('loginUserEmailFld')).toBeVisible();
  await expect(page.locator('div[qxclass="qx.ui.basic.Label"]').filter({ hasText: /^Disclaimer$/ })).toBeVisible();
});

for (const viewport of [
  { width: 390, height: 806 },
  { width: 1366, height: 768 },
]) {
  test(`Login carousel displays only the selected announcement at ${viewport.width}x${viewport.height}`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await openLogin(page, [
      announcement('first', 'First announcement', longDescription),
      announcement('second', 'Second announcement', longDescription),
      announcement('third', 'Third announcement', longDescription),
    ]);
    if (viewport.width < 600) {
      await expect(page.locator('div[qxclass="osparc.TooSmallDialog"]')).toBeVisible();
      await page.evaluate(() => {
        const element = document.querySelector('div[qxclass="osparc.TooSmallDialog"]');
        const dialog = qx.ui.core.Widget.getWidgetByElement(element);
        dialog.getChildControl('close-button').getContentElement().getDomElement()
          .setAttribute('data-test-size-warning-close', '');
      });
      await page.locator('[data-test-size-warning-close]').click();
    }

    const carouselLayout = () => page.evaluate(() => {
      const element = Array.from(document.querySelectorAll('div')).find(node =>
        node.textContent === 'First announcement' && qx.ui.core.Widget.getWidgetByElement(node)
      );
      let carousel = qx.ui.core.Widget.getWidgetByElement(element);
      while (carousel && !(carousel instanceof osparc.widget.SlideBar)) {
        carousel = carousel.getLayoutParent();
      }
      const pane = carousel.getChildControl('scrollpane').getContentElement().getDomElement().getBoundingClientRect();
      const slides = carousel.getChildren().map(slide => {
        const bounds = slide.getContentElement().getDomElement().getBoundingClientRect();
        const scroll = slide instanceof qx.ui.container.Scroll ? slide : slide.getChildren()[0];
        const card = scroll.getContentElement().getDomElement().getBoundingClientRect();
        return { left: bounds.left, right: bounds.right, cardLeft: card.left, cardRight: card.right };
      });
      const buttons = {};
      ['backward', 'forward'].forEach(direction => {
        const button = carousel.getChildControl(`button-${direction}`).getContentElement().getDomElement();
        if (button) {
          button.setAttribute(`data-test-carousel-${direction}`, '');
          const bounds = button.getBoundingClientRect();
          buttons[direction] = { left: bounds.left, right: bounds.right };
        }
      });
      return { left: pane.left, right: pane.right, slides, buttons };
    });

    const expectSelected = async selected => {
      await expect.poll(async () => {
        const { left, right, slides } = await carouselLayout();
        return slides.every((slide, index) => {
          if (index < selected) {
            return slide.right <= left;
          }
          if (index > selected) {
            return slide.left >= right;
          }
          return slide.left >= left && slide.right <= right;
        });
      }).toBe(true);
    };

    const expectArrowClear = async (direction, selected) => {
      await expect(page.locator(`[data-test-carousel-${direction}]`)).toBeVisible();
      await expect.poll(async () => {
        const { slides, buttons } = await carouselLayout();
        return direction === 'backward'
          ? buttons.backward.right <= slides[selected].cardLeft
          : buttons.forward.left >= slides[selected].cardRight;
      }).toBe(true);
    };

    await expectSelected(0);
    await expect(page.locator('[data-test-carousel-backward]')).toBeHidden();
    await expectArrowClear('forward', 0);
    await expect.poll(async () => {
      const { slides } = await carouselLayout();
      return slides[0].cardLeft - slides[0].left;
    }).toBe(0);
    await page.locator('[data-test-carousel-forward]').click();
    await expectSelected(1);
    await expectArrowClear('backward', 1);
    await expectArrowClear('forward', 1);
    await page.locator('[data-test-carousel-forward]').click();
    await expectSelected(2);
    await expectArrowClear('backward', 2);
    await expect(page.locator('[data-test-carousel-forward]')).toBeHidden();
    await expect.poll(async () => {
      const { slides } = await carouselLayout();
      return slides[2].right - slides[2].cardRight;
    }).toBe(0);
    await page.locator('[data-test-carousel-backward]').click();
    await expectSelected(1);
    await page.locator('[data-test-carousel-backward]').click();
    await expectSelected(0);
  });
}

test('Login scrolls each announcement independently when the carousel contains a long message', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 768 });
  await openLogin(page, [
    announcement('first', 'First announcement', longDescription),
    announcement('second', 'Second announcement', longDescription),
  ]);
  const first = await loginAnnouncementLayout(page, 'First announcement');
  const second = await loginAnnouncementLayout(page, 'Second announcement');
  expect(first.scrollY).toBeGreaterThan(0);
  expect(first.scrollX).toBe(0);
  expect(second.scrollY).toBeGreaterThan(0);
  expect(second.scrollPosition).toBe(0);

  const dragScrollbar = async title => {
    await page.evaluate(titleText => {
      const element = Array.from(document.querySelectorAll('div')).find(node =>
        node.textContent === titleText && qx.ui.core.Widget.getWidgetByElement(node)
      );
      let widget = qx.ui.core.Widget.getWidgetByElement(element);
      while (widget && !(widget instanceof qx.ui.container.Scroll)) {
        widget = widget.getLayoutParent();
      }
      widget.getChildControl('scrollbar-y').getChildControl('slider').getChildControl('knob')
        .getContentElement().getDomElement().setAttribute('data-test-scrollbar-knob', titleText);
    }, title);
    const knob = page.locator(`[data-test-scrollbar-knob="${title}"]`);
    await expect(knob).toBeVisible();
    await knob.hover();
    const bounds = await knob.boundingBox();
    await page.mouse.move(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2);
    await page.mouse.down();
    await page.mouse.move(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2 + 80, { steps: 10 });
    await page.mouse.up();
    await expect.poll(async () => (await loginAnnouncementLayout(page, title)).scrollPosition).toBeGreaterThan(0);
  };

  await dragScrollbar('First announcement');
  const firstPosition = (await loginAnnouncementLayout(page, 'First announcement')).scrollPosition;
  expect((await loginAnnouncementLayout(page, 'Second announcement')).scrollPosition).toBe(0);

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
  await dragScrollbar('Second announcement');
  expect((await loginAnnouncementLayout(page, 'First announcement')).scrollPosition).toBe(firstPosition);
});

for (const scenario of [
  { name: 'one announcement', announcements: 1, maintenance: false },
  { name: 'scheduled maintenance', announcements: 0, maintenance: true },
  { name: 'permanent scheduled maintenance', announcements: 0, maintenance: true, permanent: true },
  { name: 'two announcements and scheduled maintenance', announcements: 2, maintenance: true },
]) {
  test(`Ribbon keeps messages and controls visible with ${scenario.name}`, async ({ page }) => {
    await page.setViewportSize({ width: 1366, height: 900 });
    const announcements = Array.from({ length: scenario.announcements }, (_, index) => ({
      ...announcement(`ribbon-${index}`, `Ribbon announcement ${index}`, `First line<br>${'Details. '.repeat(15)}${'x'.repeat(100)}`),
      widgets: ['ribbon'],
    }));
    const start = Date.now() + (scenario.permanent ? 30 : 120) * 60 * 1000;
    const maintenance = {
      start: new Date(start).toISOString(),
      end: new Date(start + 60 * 60 * 1000).toISOString(),
      reason: `Maintenance reason ${'details. '.repeat(15)}${'x'.repeat(100)}`,
    };
    await page.route('**/v0/announcements', route => route.fulfill({ json: { data: announcements } }));
    await page.route('**/v0/scheduled_maintenance', route => route.fulfill({
      json: { data: scenario.maintenance ? JSON.stringify(maintenance) : null },
    }));
    await page.route('https://www.gravatar.com/**', route => route.abort());
    await page.route('https://ui-avatars.com/**', route => route.abort());
    const announcementsResponse = page.waitForResponse('**/v0/announcements');
    await page.goto(url);
    await announcementsResponse;
    await expect(page.getByTestId('loginUserEmailFld')).toBeVisible();

    const maintenanceResponse = page.waitForResponse('**/v0/scheduled_maintenance');
    await page.evaluate(() => {
      const box = new qx.ui.container.Composite(new qx.ui.layout.VBox());
      const navigation = new qx.ui.container.Composite(new qx.ui.layout.HBox()).set({ height: 50 });
      navigation.add(new qx.ui.core.Spacer(), { flex: 1 });
      navigation.add(new osparc.navigation.UserMenuButton());
      box.add(osparc.notification.RibbonNotifications.getInstance());
      box.add(navigation);
      qx.core.Init.getApplication().getRoot().add(box, { top: 0, left: 0, right: 0 });
      window.announcementTestBox = box;
      osparc.MaintenanceTracker.getInstance().startTracker();
    });
    await maintenanceResponse;

    const expected = [
      ...(scenario.maintenance ? ['Maintenance reason'] : []),
      ...announcements.map(item => item.title),
    ];
    const verifyLayout = async () => expect.poll(async () => page.evaluate(messages => {
      const box = window.announcementTestBox;
      const navigationWidget = box.getChildren()[1];
      const navigation = navigationWidget.getContentElement().getDomElement().getBoundingClientRect();
      const user = navigationWidget.getChildren()[1].getContentElement().getDomElement().getBoundingClientRect();
      const ribbonElement = box.getChildren()[0].getContentElement().getDomElement();
      const ribbon = ribbonElement.getBoundingClientRect();
      const labels = Array.from(ribbonElement.querySelectorAll('div')).filter(node =>
        qx.ui.core.Widget.getWidgetByElement(node)?.classname === 'qx.ui.basic.Label'
      );
      const rows = messages.map(message => {
        const text = labels.find(node => node.textContent.includes(message));
        if (!text) {
          return null;
        }
        let row = qx.ui.core.Widget.getWidgetByElement(text).getLayoutParent();
        while (row && !(row instanceof qx.ui.container.Composite)) {
          row = row.getLayoutParent();
        }
        if (!row?.getBounds()) {
          return null;
        }
        const bounds = row.getContentElement().getDomElement().getBoundingClientRect();
        const textBounds = text.getBoundingClientRect();
        const buttons = row.getChildren().filter(child => child instanceof qx.ui.form.Button);
        return {
          background: row.getBackgroundColor(),
          horizontalOverflow: text.scrollWidth > text.clientWidth,
          verticalOverflow: text.scrollHeight > text.clientHeight || textBounds.bottom > bounds.bottom,
          warningIcon: row.getChildren().some(child =>
            child instanceof qx.ui.basic.Image && child.getSource() === '@FontAwesomeSolid/exclamation-triangle/14'
          ),
          controlsInside: buttons.every(button => {
            const rect = button.getContentElement().getDomElement().getBoundingClientRect();
            return rect.left >= 0 && rect.right <= innerWidth;
          }),
          buttonCount: buttons.length,
          lineBreakPreserved: message.startsWith('Ribbon') ? !!text.querySelector('br') : true,
        };
      });
      return {
        rows,
        announcements: labels.filter(label => label.textContent.includes('Ribbon announcement ')).length,
        maintenance: labels.filter(label => label.textContent.includes('Maintenance reason')).length,
        navigationBelow: navigation.top >= ribbon.bottom,
        userInside: user.left >= 0 && user.right <= innerWidth,
      };
    }, expected)).toEqual({
      rows: expected.map(message => ({
        background: message.startsWith('Ribbon') ? 'strong-main' : 'warning-yellow',
        horizontalOverflow: false,
        verticalOverflow: false,
        warningIcon: !message.startsWith('Ribbon'),
        controlsInside: true,
        buttonCount: message.startsWith('Ribbon') ? 2 : scenario.permanent ? 0 : 1,
        lineBreakPreserved: true,
      })),
      announcements: scenario.announcements,
      maintenance: scenario.maintenance ? 1 : 0,
      navigationBelow: true,
      userInside: true,
    });

    for (const width of [1920, 1366, 1000, 640]) {
      await page.setViewportSize({ width, height: 900 });
      await verifyLayout();
    }
  });
}
