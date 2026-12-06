(function() {
    "use strict";

    const select = (el, all = false) => {
      el = el.trim()
      if (all) {
        return [...document.querySelectorAll(el)]
      } else {
        return document.querySelector(el)
      }
    }

    const on = (type, el, listener, all = false) => {
      let selectEl = select(el, all)
      if (selectEl) {
        if (all) {
          selectEl.forEach(e => e.addEventListener(type, listener))
        } else {
          selectEl.addEventListener(type, listener)
        }
      }
    }

    document.addEventListener('DOMContentLoaded', function() {
        const copyright = document.getElementById("copyright");
        if (copyright) {
            var date = new Date();
            var year = date.getFullYear();
            copyright.innerHTML = `<p>© ${year} NEBULA. All rights reserved. (AGPL-3.0)</p>`;
        }
    });

    on('click', '.mobile-nav-toggle', function(e) {
      const nav = select('#navbar')
      const open = nav.classList.toggle('navbar-mobile')
      this.setAttribute('aria-expanded', String(open))
      this.setAttribute('aria-label', open ? 'Close navigation' : 'Open navigation')
      const icon = this.querySelector('[aria-hidden]')
      if (icon) icon.textContent = open ? '×' : '☰'
    })

    on('click', '.navbar .dropdown > a', function(e) {
      e.preventDefault()
      const isMobile = select('#navbar').classList.contains('navbar-mobile')
      if (isMobile) {
        const expanded = this.nextElementSibling.classList.toggle('dropdown-active')
        this.setAttribute('aria-expanded', String(expanded))
      }
    }, true)

    let preloader = select('#preloader');
    if (preloader) {
      window.addEventListener('load', () => {
        preloader.remove()
      });
    }

  })()
