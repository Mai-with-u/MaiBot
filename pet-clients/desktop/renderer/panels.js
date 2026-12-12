// Coordinates are relative to the native work-area viewport, in CSS pixels.
window.installPetPanels = ({stage, reposition, open, unavailable}) => {
  const bridge = window.desktopPetBridge;
  let anchor, temporary = false;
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
    void bridge.skinBounds(left, pet.offsetWidth - left, top);
    layout();
  });
  window.addEventListener('resize', layout);

  window.addEventListener('desktop-panel', async ({detail: mode}) => {
    if (mode === 'explore' && document.getElementById('orb-explore').hidden) {
      unavailable();
      return;
    }
    await bridge.panelInput(true);
    temporary = stage.hasAttribute('data-game-mode');
    stage.inert = false;
    open(mode);
  });
  return mode => {
    const active = mode !== 'idle' && mode !== 'menu';
    void bridge.panelOpen(active);
    if (active || !temporary) return;
    temporary = false;
    stage.inert = stage.hasAttribute('data-game-mode');
    void bridge.panelInput(false);
  };
};
