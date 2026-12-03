-- Point links between chapters at the generated HTML pages instead of the Markdown sources.
function Link(el)
  el.target = el.target:gsub("^(%d%d%-[%w%-]+)%.md(#?.*)$", "%1.html%2")
  el.target = el.target:gsub("^README%.md(#?.*)$", "README.html%1")
  return el
end
