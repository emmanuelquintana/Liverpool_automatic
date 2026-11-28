const itemNameSelector = '[class*="_OrderItem_item_name__"]';
const itemRowSelector = '[class*="_OrderItem_item_container__"]';

function itemNodeVisible(node) {
  return node.getClientRects().length > 0 &&
    getComputedStyle(node).visibility === 'visible' &&
    !node.closest('[hidden], [inert], [aria-hidden="true"]');
}

function itemNameNodes(scope = document) {
  return [...scope.querySelectorAll(itemNameSelector)].filter(
    node => itemNodeVisible(node) && node.textContent.trim()
  );
}

function itemParts(name, boundary = document.body) {
  let fallback = null;
  for (let root = name.parentElement; root && root !== boundary; root = root.parentElement) {
    if (itemNameNodes(root).length !== 1) break;
    if (!root.matches('.MuiGrid-container, [class*="_OrderItem_item__"], article, [role="listitem"]')) continue;

    const heading = [...root.querySelectorAll(
      '[class*="_OrderItem_item_title__"], h2, h3, h4, h5, h6, [role="heading"]'
    )].find(node => itemNodeVisible(node) && /^detalle\s+del\s+producto\s*:?$/i.test(node.textContent.trim()));
    if (!heading) continue;

    let detail = heading.parentElement;
    while (detail !== root && !detail.querySelector(itemRowSelector)) detail = detail.parentElement;
    if (detail === root || ![...detail.querySelectorAll(itemRowSelector)].some(itemNodeVisible)) continue;

    const photos = [...root.querySelectorAll('img')].filter(itemNodeVisible);
    const image = photos.find(img => img.closest('.MuiCardMedia-root') ||
      /liverpool\.com\.mx|\/xl\//i.test(img.currentSrc || img.getAttribute('src') || '')) ||
      photos[0];
    if (image) return { root, detail, image };
    fallback ??= { root, detail, image };
  }
  return fallback;
}

function stageItemCapture(index, expectedTitle) {
  const name = itemNameNodes()[index];
  if (!name || (expectedTitle && name.textContent.trim() !== expectedTitle)) return null;

  const parts = itemParts(name);
  if (!parts?.image) return null;
  const { root, image } = parts;
  image.loading = 'eager';
  if (!image.complete || !image.naturalWidth) return null;

  const stage = document.createElement('div');
  stage.style.cssText = 'position:absolute;top:0;left:0;z-index:2147483647;background:#fff;' +
    'padding:16px;overflow:visible;pointer-events:none;box-sizing:content-box;';
  const clone = root.cloneNode(true);
  clone.style.setProperty('width', root.getBoundingClientRect().width + 'px', 'important');
  clone.style.setProperty('box-sizing', 'border-box', 'important');
  clone.style.setProperty('margin', '0', 'important');
  stage.append(clone);
  document.body.append(stage);
  return stage;
}

function measureItemCapture(stage) {
  const [name] = itemNameNodes(stage);
  const parts = name && itemParts(name, stage);
  if (!parts?.image?.complete || !parts.image.naturalWidth || document.fonts.status === 'loading') return null;

  const rows = [...parts.detail.querySelectorAll(itemRowSelector)].filter(itemNodeVisible);
  const rects = [name, parts.image, parts.detail, ...rows].map(node => node.getBoundingClientRect());
  if (rects.some(rect => rect.width <= 0 || rect.height <= 0)) return null;

  const padding = 8;
  const left = Math.floor(Math.min(...rects.map(rect => rect.left)) + window.scrollX - padding);
  const top = Math.floor(Math.min(...rects.map(rect => rect.top)) + window.scrollY - padding);
  const right = Math.ceil(Math.max(...rects.map(rect => rect.right)) + window.scrollX + padding);
  const bottom = Math.ceil(Math.max(...rects.map(rect => rect.bottom)) + window.scrollY + padding);
  const bounds = stage.getBoundingClientRect();
  if (left < Math.floor(bounds.left + window.scrollX) || top < Math.floor(bounds.top + window.scrollY) ||
      right > Math.ceil(bounds.right + window.scrollX) || bottom > Math.ceil(bounds.bottom + window.scrollY)) return null;

  return { clip: { x: left, y: top, width: right - left, height: bottom - top, scale: 1 }, dpr: window.devicePixelRatio };
}
