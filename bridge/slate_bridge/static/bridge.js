// The pages work without this: it adds a Show button to passwords, and tells
// the server which time zone somebody new is in.
'use strict'

for (const button of document.querySelectorAll('button[data-reveal]')) {
  const input = button.parentElement.querySelector('input')
  const label = button.querySelector('span')
  button.hidden = false
  button.setAttribute('aria-label', 'Show password')
  button.addEventListener('click', () => {
    const show = input.type === 'password'
    input.type = show ? 'text' : 'password'
    label.textContent = show ? 'Hide' : 'Show'
    button.setAttribute('aria-label', show ? 'Hide password' : 'Show password')
    input.focus()
  })
}

const zone = document.querySelector('input[name=zone]')
if (zone) zone.value = Intl.DateTimeFormat().resolvedOptions().timeZone || ''
