'use strict';
(() => {
  const video = document.getElementById('home-video');
  const button = document.querySelector('.hero-video-play');
  const error = document.querySelector('.hero-video-error');
  if (!video || !button || !error) return;
  video.controls = false;
  button.hidden = false;
  const failed = () => {
    video.controls = true;
    button.hidden = false;
    error.hidden = false;
  };
  button.addEventListener('click', async () => {
    error.hidden = true;
    video.controls = true;
    button.hidden = true;
    video.focus();
    try { await video.play(); } catch { failed(); }
  });
  video.addEventListener('error', failed);
  video.addEventListener('playing', () => { button.hidden = true; error.hidden = true; });
})();
