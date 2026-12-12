// Coordinates are relative to the native work-area viewport, in CSS pixels.
window.installPetPanels = ({stage, reposition, open, unavailable}) => {
  const bridge = window.desktopPetBridge;
  let anchor, temporary = false;
  const report = action => error => console.error(`桌宠${action}失败：`, error);
  window.addEventListener('desktop-game-mode', ({detail}) => {
    if (!detail) temporary = false;
  });
  function layout() {
    if (!anchor) return;
    const {x, y} = anchor;
    const petTop = parseFloat(getComputedStyle(stage).getPropertyValue('--pet-top'));
    const above = y - petTop - 12;
    const below = innerHeight - y - 24;
    // Keep the current side near the crossover to prevent flicker while dragging.
    const wasBelow = stage.dataset.side === 'below';
    const flip = above < (wasBelow ? 344 : 320) && below > above + (wasBelow ? -12 : 12);
    stage.dataset.side = flip ? 'below' : 'above';
    stage.style.height = `${y}px`;
    stage.style.left = `${x - 130}px`;
    stage.style.setProperty('--panel-shift', `${130 - x}px`);
    stage.style.setProperty('--panel-space', `${flip ? below : above}px`);
    reposition();
  }
  window.addEventListener('desktop-anchor', ({detail}) => {
    if (anchor?.x === detail.x && anchor.y === detail.y) return;
    anchor = detail;
    layout();
  });
  window.addEventListener('pet-skin-changed', () => {
    // Use the installed canvas, not the bubble anchor or animated hit region.
    const pet = document.getElementById('pet');
    const left = 130 - pet.offsetLeft;
    const top = pet.offsetHeight + parseFloat(getComputedStyle(pet).bottom);
    bridge.skinBounds(left, pet.offsetWidth - left, top).catch(report('同步皮肤边界'));
    layout();
  });
  window.addEventListener('resize', layout);

  window.addEventListener('desktop-panel', async ({detail: mode}) => {
    if (mode === 'explore' && document.getElementById('orb-explore').hidden) {
      unavailable();
      return;
    }
    try {
      await bridge.panelInput(true);
    } catch (error) {
      report('开启面板输入')(error);
      return;
    }
    temporary = stage.hasAttribute('data-game-mode');
    stage.inert = false;
    open(mode);
  });
  return mode => {
    const active = mode !== 'idle' && mode !== 'menu';
    bridge.panelOpen(active).catch(report('同步面板状态'));
    if (active || !temporary) return;
    temporary = false;
    stage.inert = stage.hasAttribute('data-game-mode');
    bridge.panelInput(false).catch(report('恢复游戏模式穿透'));
  };
};
