# Copyright (C) 2013-2018 YouCompleteMe contributors
#
# This file is part of YouCompleteMe.
#
# YouCompleteMe is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# YouCompleteMe is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with YouCompleteMe.  If not, see <http://www.gnu.org/licenses/>.

from __future__ import annotations

from collections.abc import Callable
from functools import partial
import logging
import json
from typing import Any, Protocol
import vim
from base64 import b64decode, b64encode
from hmac import compare_digest
from http.client import HTTPResponse
from urllib.parse import urljoin, urlparse, urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from ycm import vimsupport
from ycm.client.request_operation import ( OperationFuture,
                                           RequestOperation,
                                           RequestOperationManager,
                                           YCM_OPERATION_ID )
from ycmd.utils import ToBytes, GetCurrentDirectory, ToUnicode
from ycmd.hmac_utils import CreateRequestHmac, CreateHmac
from ycmd.responses import ServerError, UnknownExtraConf


HTTP_SERVER_ERROR = 500

_HEADERS = { 'content-type': 'application/json' }
_CONNECT_TIMEOUT_SEC = 0.01
# Setting this to None seems to screw up the Requests/urllib3 libs.
_READ_TIMEOUT_SEC = 30
_HMAC_HEADER = 'x-ycm-hmac'
_logger = logging.getLogger( __name__ )


class _ResponseFuture( OperationFuture, Protocol ):
  def result( self ) -> Any:
    ...


  def add_done_callback(
      self,
      callback: Callable[ [ _ResponseFuture ], None ]
  ) -> None:
    ...


class BaseRequest:

  def __init__(
      self,
      request_operation_manager: RequestOperationManager | None = None
  ) -> None:
    self._should_resend = False
    self._request_operation_manager = request_operation_manager
    self._request_operation: RequestOperation | None = None


  def Start( self ):
    pass


  def Done( self ):
    return True


  def Response( self ):
    return {}


  def ShouldResend( self ):
    return self._should_resend


  def HandleFuture( self,
                    future: _ResponseFuture,
                    display_message: bool = True,
                    truncate_message: bool = False,
                    *,
                    response_is_decoded: bool = False ) -> Any:
    """Get the server response from a |future| object and catch any exception
    while doing so. If an exception is raised because of a unknown
    .ycm_extra_conf.py file, load the file or ignore it after asking the user.
    An identical request should be sent again to the server. For other
    exceptions, log the exception and display its message to the user on the Vim
    status line. Unset the |display_message| parameter to hide the message from
    the user. Set the |truncate_message| parameter to avoid hit-enter prompts
    from this message."""
    try:
      try:
        if response_is_decoded:
          return future.result()
        return _JsonFromFuture( future )
      except UnknownExtraConf as e:
        if vimsupport.Confirm( str( e ) ):
          _LoadExtraConfFile( e.extra_conf_file )
        else:
          _IgnoreExtraConfFile( e.extra_conf_file )
        self._should_resend = True
    except URLError as e:
      # We don't display this exception to the user since it is likely to happen
      # for each subsequent request (typically if the server crashed) and we
      # don't want to spam the user with it.
      _logger.error( e )

    except Exception as e:
      _logger.exception( 'Error while handling server response' )
      if display_message:
        DisplayServerException( e, truncate_message )

    return None


  # This method blocks
  # |timeout| is num seconds to tolerate no response from server before giving
  # up; see Requests docs for details (we just pass the param along).
  # See the HandleFuture method for the |display_message| and |truncate_message|
  # parameters.
  def GetDataFromHandler( self,
                          handler,
                          timeout = _READ_TIMEOUT_SEC,
                          display_message = True,
                          truncate_message = False,
                          payload = None ):
    return self.HandleFuture(
        self.GetDataFromHandlerAsync( handler, timeout, payload ),
        display_message,
        truncate_message )


  def GetDataFromHandlerAsync( self,
                               handler,
                               timeout = _READ_TIMEOUT_SEC,
                               payload = None ):
    return BaseRequest._TalkToHandlerAsync(
        '', handler, 'GET', timeout, payload )


  # This is the blocking version of the method. See below for async.
  # |timeout| is num seconds to tolerate no response from server before giving
  # up; see Requests docs for details (we just pass the param along).
  # See the HandleFuture method for the |display_message| and |truncate_message|
  # parameters.
  def PostDataToHandler( self,
                         data,
                         handler,
                         timeout = _READ_TIMEOUT_SEC,
                         display_message = True,
                         truncate_message = False ):
    return self.HandleFuture(
        BaseRequest.PostDataToHandlerAsync( data, handler, timeout ),
        display_message,
        truncate_message )


  def PostCancellableDataToHandlerAsync(
      self,
      data: dict[ str, object ],
      handler: str,
      timeout: float = _READ_TIMEOUT_SEC
  ) -> _ResponseFuture:
    if self._request_operation_manager is None:
      raise RuntimeError(
        'A request operation manager is required for cancellable requests' )

    self.Cancel()
    operation = self._request_operation_manager.StartOperation( data )
    self._request_operation = operation
    _logger.debug(
      'Sending cancellable HTTP request to %s as operation %d',
      handler,
      operation.operation_id
    )

    try:
      future = BaseRequest.PostDataToHandlerAsync(
        data,
        handler,
        timeout
      )
    except Exception:
      operation.FinishWithoutFuture()
      self._request_operation = None
      raise

    operation.AttachFuture( future )
    return future


  def Cancel( self ) -> None:
    operation = self._request_operation
    self._request_operation = None
    if operation is not None:
      operation.Cancel()


  # This returns a future! Use HandleFuture to get the value.
  # |timeout| is num seconds to tolerate no response from server before giving
  # up; see Requests docs for details (we just pass the param along).
  @staticmethod
  def PostDataToHandlerAsync(
      data: dict[ str, object ],
      handler: str,
      timeout: float = _READ_TIMEOUT_SEC,
      *,
      decode_response: bool = False
  ) -> _ResponseFuture:
    return BaseRequest._TalkToHandlerAsync(
      data, handler, 'POST', timeout, decode_response = decode_response )


  # This returns a future! Use HandleFuture to get the value.
  # |method| is either 'POST' or 'GET'.
  # |timeout| is num seconds to tolerate no response from server before giving
  # up; see Requests docs for details (we just pass the param along).
  @staticmethod
  def _TalkToHandlerAsync(
      data: dict[ str, object ] | str,
      handler: str,
      method: str,
      timeout: float = _READ_TIMEOUT_SEC,
      payload: dict[ str, object ] | None = None,
      *,
      decode_response: bool = False
  ) -> _ResponseFuture:
    def _MakeRequest() -> object:
      request_uri = _BuildUri( handler )

      if method == 'POST':
        sent_data = _ToUtf8Json( data )
        headers = BaseRequest._ExtraHeaders( method,
                                             request_uri,
                                             sent_data )
        _logger.debug( 'POST %s\n%s\n%s', request_uri, headers, sent_data )
      else:
        headers = BaseRequest._ExtraHeaders( method, request_uri )
        if payload:
          request_uri += ToBytes( f'?{ urlencode( payload ) }' )

        _logger.debug( 'GET %s (%s)\n%s', request_uri, payload, headers )
      open_response = partial(
        urlopen,
        Request(
          ToUnicode( request_uri ),
          data = sent_data if data else None,
          headers = headers,
          method = method ),
        timeout = max( _CONNECT_TIMEOUT_SEC, timeout ) )

      if decode_response:
        return _ReadJsonResponse( open_response )
      return open_response()

    return BaseRequest.Executor().submit( _MakeRequest )


  @staticmethod
  def _ExtraHeaders( method, request_uri, request_body = None ):
    if not request_body:
      request_body = bytes( b'' )
    headers = dict( _HEADERS )
    headers[ _HMAC_HEADER ] = b64encode(
        CreateRequestHmac( ToBytes( method ),
                           ToBytes( urlparse( request_uri ).path ),
                           request_body,
                           BaseRequest.hmac_secret ) )
    return headers


  # This method exists to avoid importing the requests module at startup;
  # reducing loading time since this module is slow to import.
  @classmethod
  def Executor( cls ):
    try:
      return cls.executor
    except AttributeError:
      from ycm.unsafe_thread_pool_executor import UnsafeThreadPoolExecutor
      cls.executor = UnsafeThreadPoolExecutor( max_workers = 30 )
      return cls.executor


  server_location = ''
  hmac_secret = ''


def SendCancellationRequest(
    request_data: dict[ str, object ]
) -> None:
  """Send a best-effort cancellation request without blocking the editor."""
  operation_id: object = request_data.get( YCM_OPERATION_ID )
  _logger.debug(
    'Sending cancellation request for operation %r',
    operation_id
  )

  try:
    future = BaseRequest.PostDataToHandlerAsync(
      request_data,
      'cancel_request'
    )
    future.add_done_callback(
      partial(
        _ConsumeCancellationResponse,
        operation_id = operation_id
      )
    )
  except Exception:
    _logger.exception(
      'Unable to send cancellation request for operation %r',
      operation_id
    )


def _ConsumeCancellationResponse(
    future: _ResponseFuture,
    *,
    operation_id: object
) -> None:
  try:
    cancellation_was_effective: object = _JsonFromFuture( future )
    _logger.debug(
      'Received cancellation response for operation %r (effective: %s)',
      operation_id,
      cancellation_was_effective
    )
  except Exception:
    # Cancellation is best-effort and its response is not user-facing. Consume
    # and close it, but do not report failures on the editor status line.
    _logger.exception(
      'Error while handling cancellation response for operation %r',
      operation_id
    )


def BuildRequestData( buffer_number = None ):
  """Build request for the current buffer or the buffer with number
  |buffer_number| if specified."""
  working_dir = GetCurrentDirectory()
  current_buffer = vim.current.buffer

  if buffer_number and current_buffer.number != buffer_number:
    # Cursor position is irrelevant when filepath is not the current buffer.
    buffer_object = vim.buffers[ buffer_number ]
    filepath = vimsupport.GetBufferFilepath( buffer_object )
    return {
      'filepath': filepath,
      'line_num': 1,
      'column_num': 1,
      'working_dir': working_dir,
      'file_data': vimsupport.GetUnsavedAndSpecifiedBufferData( buffer_object,
                                                                filepath )
    }

  current_filepath = vimsupport.GetBufferFilepath( current_buffer )
  line, column = vimsupport.CurrentLineAndColumn()

  return {
    'filepath': current_filepath,
    'line_num': line + 1,
    'column_num': column + 1,
    'working_dir': working_dir,
    'file_data': vimsupport.GetUnsavedAndSpecifiedBufferData( current_buffer,
                                                              current_filepath )
  }


def BuildRequestDataForLocation( file : str, line : int, column : int ):
  buffer_number = vimsupport.GetBufferNumberForFilename(
      file,
      create_buffer_if_needed = True )
  try:
    vim.eval( f'bufload( "{ file }" )' )
  except vim.error as e:
    if 'E325' not in str( e ):
      raise
  buffer = vim.buffers[ buffer_number ]
  file_data = vimsupport.GetUnsavedAndSpecifiedBufferData( buffer, file )
  return {
    'filepath': file,
    'line_num': line,
    'column_num': column,
    'working_dir': GetCurrentDirectory(),
    'file_data': file_data
  }


def _JsonFromFuture( future: _ResponseFuture ) -> object:
  return _ReadJsonResponse( future.result )


def _ReadJsonResponse( open_response: Callable[ [], HTTPResponse ] ) -> object:
  try:
    response = open_response()
  except HTTPError as error_response:
    try:
      if error_response.code != HTTP_SERVER_ERROR:
        raise

      response_text = error_response.read()
    finally:
      error_response.close()

    if response_text:
      raise MakeServerException( json.loads( response_text ) )
    return None

  try:
    response_text = response.read()
    _ValidateResponseObject( response, response_text )
  finally:
    response.close()

  if response_text:
    return json.loads( response_text )
  return None


def _LoadExtraConfFile( filepath ):
  BaseRequest().PostDataToHandler( { 'filepath': filepath },
                                   'load_extra_conf_file' )


def _IgnoreExtraConfFile( filepath ):
  BaseRequest().PostDataToHandler( { 'filepath': filepath },
                                   'ignore_extra_conf_file' )


def DisplayServerException( exception, truncate_message = False ):
  serialized_exception = str( exception )

  # We ignore the exception about the file already being parsed since it comes
  # up often and isn't something that's actionable by the user.
  if 'already being parsed' in serialized_exception:
    return
  vimsupport.PostVimMessage( serialized_exception, truncate = truncate_message )


def _ToUtf8Json( data ):
  return ToBytes( json.dumps( data ) if data else None )


def _ValidateResponseObject( response, response_text ):
  if not response_text:
    return
  our_hmac = CreateHmac( response_text, BaseRequest.hmac_secret )
  their_hmac = ToBytes( b64decode( response.headers[ _HMAC_HEADER ] ) )
  if not compare_digest( our_hmac, their_hmac ):
    raise RuntimeError( 'Received invalid HMAC for response!' )


def _BuildUri( handler ):
  return ToBytes( urljoin( BaseRequest.server_location, handler ) )


def MakeServerException( data ):
  _logger.debug( 'Server exception: %s', data )
  if data[ 'exception' ][ 'TYPE' ] == UnknownExtraConf.__name__:
    return UnknownExtraConf( data[ 'exception' ][ 'extra_conf_file' ] )

  return ServerError( f'{ data[ "exception" ][ "TYPE" ] }: '
                      f'{ data[ "message" ] }' )
