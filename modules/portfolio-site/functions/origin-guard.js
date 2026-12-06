  var origin = request.headers['x-docs-origin'];
  if (!origin || origin.value !== '__SECRET__') {
    return { statusCode: 403, statusDescription: 'Forbidden' };
  }
