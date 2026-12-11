function handler(event) {
  var request = event.request;
  __ORIGIN_GUARD__
  var uri = request.uri;
  if (uri.endsWith('/')) {
    request.uri = uri + 'index.html';
  } else if (!uri.split('/').pop().includes('.')) {
    request.uri = uri + '.html';
  }
  return request;
}
