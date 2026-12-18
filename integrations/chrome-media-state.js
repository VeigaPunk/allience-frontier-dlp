(() => {
  const video = document.querySelector("video");
  const player = document.getElementById("movie_player");
  if (!video || !player) {
    return JSON.stringify({paused: true, ended: false, events: [], id: null, endpoint: null});
  }

  if (!window.__afdMediaEnd || window.__afdMediaEnd.video !== video) {
    const events = [];
    window.__afdMediaEnd = {video, events};
    for (const type of ["playing", "play", "pause", "ended"]) {
      video.addEventListener(type, () => {
        events.push({type, id: player.getVideoData().video_id});
      });
    }
  }

  const events = window.__afdMediaEnd.events.splice(0);
  const id = player.getVideoData().video_id;
  const resources = performance.getEntriesByType("resource");
  let endpoint = null;
  for (let index = resources.length - 1; index >= 0 && endpoint === null; index -= 1) {
    try {
      const url = new URL(resources[index].name);
      if (/(^|\.)googlevideo\.com$/.test(url.hostname) && url.pathname === "/videoplayback") {
        endpoint = url.searchParams.get("id");
      }
    } catch (_error) {
      // A malformed third-party resource is not evidence about the captured media.
    }
  }

  return JSON.stringify({
    paused: video.paused,
    ended: video.ended,
    t: +video.currentTime.toFixed(2),
    vvol: +video.volume.toFixed(4),
    ad: player.classList.contains("ad-showing"),
    id,
    endpoint,
    events,
  });
})()
