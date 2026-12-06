function handler(event) {
  var request = event.request;
  __ORIGIN_GUARD__
  var uri = request.uri;
  if (uri.endsWith('/')) {
    request.uri = uri + 'index.html';
  } else if (!uri.split('/').pop().includes('.')) {
    // Leading slashes collapse, so //host/path cannot become a redirect to another site.
    return { statusCode: 301, statusDescription: 'Moved Permanently', headers: { location: { value: '/' + uri.replace(/^\/+/, '') + '/' } } };
  }
  return request;
}
