declare module 'cytoscape-fcose' {
  import cytoscape from 'cytoscape'
  const fcose: (cy: typeof cytoscape) => void
  export default fcose
}
