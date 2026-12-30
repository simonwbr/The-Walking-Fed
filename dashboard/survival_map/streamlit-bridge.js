/*
 * Minimal Streamlit component protocol (what streamlit-component-lib does), without a build step.
 * Python sends: tiles_url and overlay (files written next to this page), height, selected, fly_to.
 * The component sends back the clicked tile: {tile_id, row, col, longitude, latitude, click}.
 */
(function () {
  "use strict";

  function send(type, payload) {
    window.parent.postMessage(Object.assign({ isStreamlitMessage: true, type }, payload), "*");
  }

  const element = document.getElementById("map");
  let controller = null;
  let tilesUrl = null;
  let flyNonce = null;
  let clicks = 0;
  let height = null;

  function setHeight(value) {
    if (value === height) return;
    height = value;
    element.style.height = `${value}px`;
    send("streamlit:setFrameHeight", { height: value });
  }

  async function onRender(args) {
    setHeight(args.height || 720);
    if (!controller) {
      controller = window.SurvivalMap.create(element, {
        onSelect(tile) {
          clicks += 1;
          send("streamlit:setComponentValue", {
            dataType: "json",
            value: {
              tile_id: tile.tile_id,
              row: tile.row,
              col: tile.col,
              longitude: tile.longitude,
              latitude: tile.latitude,
              click: `${Date.now()}-${clicks}`,
            },
          });
        },
      });
    }
    if (args.tiles_url !== tilesUrl) {
      tilesUrl = args.tiles_url;
      try {
        const data = await window.SurvivalMap.load(tilesUrl, (text) => controller.showStatus(text));
        controller.setData(data, { image: args.overlay.url, bounds: args.overlay.bounds });
      } catch (error) {
        controller.showStatus(`Could not load the map data: ${error.message}`);
        tilesUrl = null;
      }
    }
    const selected = args.selected;
    controller.select(selected ? selected.row : null, selected ? selected.col : null);
    const fly = args.fly_to;
    if (fly && fly.nonce !== flyNonce) {
      flyNonce = fly.nonce;
      controller.flyTo(fly.longitude, fly.latitude, fly.zoom || 11);
    }
  }

  window.addEventListener("message", (event) => {
    if (event.data && event.data.type === "streamlit:render") onRender(event.data.args || {});
  });
  send("streamlit:componentReady", { apiVersion: 1 });
})();
